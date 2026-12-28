"""Deliver each workflow's run-ended events to the refinement service (ADR-0093)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, NamedTuple

import httpx
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import DataRemoval, TraceFolder, TraceRun, WorkflowRunEvent
from ge_api.services.ask_consumer import (
    FIRST_BACKOFF_SECONDS,
    LAST_BACKOFF_SECONDS,
    rest,
)
from ge_api.services.live_changes import notify_refinement
from ge_api.services.refinement_service import STEP_SECONDS
from ge_api.services.worker_wakes import (
    DELIVERY_BACKOFF_SECONDS,
    QUEUE_CHANNEL,
    RUN_END_EVENTS_SUBJECT,
    wait_for_change,
    worker_wakes,
)
from ge_api.settings import ApiSettings
from ge_worker.settings import sends_to_refinement

logger = logging.getLogger(__name__)

#: Cloud Run's own default request timeout ("5 minutes (300 seconds)", its
#: configuring/request-timeout page, read 2026-12-23): no answer comes after it.
ANSWER_SECONDS = 300.0
EVENTS_PATH = "/events/runs"
_TO_SEND = sa.and_(
    WorkflowRunEvent.delivered_at.is_(None), WorkflowRunEvent.refused_at.is_(None)
)


def _lane_not_deleting() -> sa.ColumnElement[bool]:
    """Whether the run's lane has no open removal waiting at the refinement service."""
    return ~sa.exists().where(
        DataRemoval.scope == "lane",
        DataRemoval.workflow_id == WorkflowRunEvent.workflow_id,
        DataRemoval.lane == TraceRun.lane,
        DataRemoval.removed_at.is_(None),
    )


#: What a status is called on the event's row; any other one is `error`.
_ERRORS = {
    401: "not_allowed",
    403: "not_allowed",
    404: "not_found",
    409: "facts_changed",
    422: "not_understood",
    503: "try_later",
}
#: The service read the event and will never take it as it is. Not 404: that is no such
#: path, never an unknown workflow, so the owner's later events would fail as well.
_FINAL = (409, 422)


class Answer(NamedTuple):
    """What came of one call: no error is delivered, a final error is not sent again."""

    error: str | None = None
    final: bool = False
    status: int | None = None


class RefinementSender:
    """Posts a JSON body to the refinement service as the Batch worker account."""

    def __init__(
        self,
        url: str,
        token: Callable[[], Awaitable[str]] | None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Send to *url*, with *token*'s Google identity where the service needs one."""
        self._url = url.rstrip("/")
        self._token = token
        self._transport = transport

    async def __call__(self, path: str, body: dict[str, Any]) -> Answer:
        """The service's answer to *body*; the log says why there was none, without the
        address, the token or the service's own text."""
        headers = {}
        try:
            if self._token is not None:
                async with asyncio.timeout(STEP_SECONDS):
                    token = await self._token()
                headers["X-Serverless-Authorization"] = f"Bearer {token}"
        except Exception as exc:  # noqa: BLE001 -- any failure means no token
            logger.warning("no Google token for %s: %s", path, type(exc).__name__)
            return Answer("no_answer")
        try:
            # One limit for the whole call: httpx's own starts again at every read.
            async with (
                asyncio.timeout(ANSWER_SECONDS),
                httpx.AsyncClient(transport=self._transport, timeout=None) as client,
            ):
                reply = await client.post(self._url + path, json=body, headers=headers)
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError) as exc:
            logger.warning("no answer from %s: %s", path, type(exc).__name__)
            return Answer("no_answer")
        if reply.status_code == httpx.codes.OK:
            return Answer()
        return Answer(
            _ERRORS.get(reply.status_code, "error"),
            reply.status_code in _FINAL,
            reply.status_code,
        )


def worker_identity(core_settings: Any, audience: str) -> Callable[[], Awaitable[str]]:
    """Google's identity token of the Batch worker account for *audience*, naming its
    email. The ambient account is the API's, whose events the service refuses."""
    credentials: Any = None
    one_at_a_time = asyncio.Lock()

    async def token() -> str:
        """The token held, or a new one once it runs out; owners' calls that need one
        together share it."""
        nonlocal credentials
        from google.auth.impersonated_credentials import IDTokenCredentials
        from google.auth.transport.requests import Request

        from ge_core.adapters.factory import gcp_worker_credentials

        async with one_at_a_time:
            if credentials is None:
                credentials = IDTokenCredentials(
                    await gcp_worker_credentials(core_settings),
                    target_audience=audience,
                    include_email=True,
                )
            if not credentials.valid:
                await asyncio.to_thread(credentials.refresh, Request())
            return str(credentials.token)

    return token


class Outbox[Key]:
    """Sends what waits for each key one call at a time, and the keys side by side, so a
    slow or failing answer to one holds up nobody else."""

    #: The wake that says there may be something new to send.
    subject: str

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        send: Callable[[str, dict[str, Any]], Awaitable[Answer]],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Read what waits from *sessions* and give it to *send*."""
        self._sessions = sessions
        self._send = send
        self._clock = clock
        self._sending: dict[Key, asyncio.Task[None]] = {}

    async def _waiting(self) -> Sequence[tuple[Key, datetime | None]]:
        """Each key something waits for, once, and when: None for now."""
        raise NotImplementedError

    async def _send_next(self, key: Key) -> None:
        """Send what is next for *key* and keep the answer."""
        raise NotImplementedError

    async def run(self, stop: asyncio.Event) -> None:
        """Send what is due at the start, on a wake and at the next one's time; the
        calls still open at *stop* are left, and sent again by the next worker."""
        backoff = FIRST_BACKOFF_SECONDS
        with worker_wakes.subscription((self.subject,)) as changed:
            try:
                while not stop.is_set():
                    changed.clear()
                    try:
                        delay = await self._start_due(changed, stop)
                    except Exception:  # noqa: BLE001 -- the rows stay for a retry
                        logger.exception("%s could not be read", self.subject)
                        await rest(stop, backoff)
                        backoff = min(LAST_BACKOFF_SECONDS, backoff * 2)
                        continue
                    backoff = FIRST_BACKOFF_SECONDS
                    await wait_for_change(changed, stop, delay)
            finally:
                calls = list(self._sending.values())
                for call in calls:
                    call.cancel()
                await asyncio.gather(*calls, return_exceptions=True)

    async def _start_due(
        self, changed: asyncio.Event, stop: asyncio.Event
    ) -> float | None:
        """Start on every key with something due and nothing being sent; the seconds to
        the next one's time, None when nothing waits for a time."""
        waiting = await self._waiting()
        now = self._clock()
        later = []
        for key, due in waiting:
            if key in self._sending:
                continue
            if due is not None and due > now:
                later.append((due - now).total_seconds())
                continue
            task = asyncio.create_task(self._send_one(key, stop))
            self._sending[key] = task
            task.add_done_callback(partial(self._done, key, changed))
        return min(later, default=None)

    def _done(self, key: Key, changed: asyncio.Event, _task: object) -> None:
        """Have the next pass send what is next for *key*, or read when it is due."""
        del self._sending[key]
        changed.set()

    async def _send_one(self, key: Key, stop: asyncio.Event) -> None:
        """Send what is next for *key*; rest after a database error."""
        try:
            await self._send_next(key)
        except Exception:  # noqa: BLE001 -- the row stays for a retry
            logger.exception("%s not sent for %s", self.subject, key)
            await rest(stop, LAST_BACKOFF_SECONDS)


def _others(owner_id: str, which: sa.ColumnElement[bool]) -> sa.Update:
    """An update of the owner's events still to send that *which* picks."""
    return (
        sa.update(WorkflowRunEvent)
        .where(
            WorkflowRunEvent.workflow_id == TraceFolder.folder_id,
            TraceFolder.owner_id == owner_id,
            _TO_SEND,
            which,
        )
        .execution_options(synchronize_session=False)
    )


class RunEndEvents(Outbox[str]):
    """Sends each owner's events, oldest first."""

    subject = RUN_END_EVENTS_SUBJECT

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        send: Callable[[str, dict[str, Any]], Awaitable[Answer]],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Start with no failure of any owner."""
        super().__init__(sessions, send, clock)
        #: Failures in a row by owner, from 0 in a new worker (ADR-0093 decision 7), and
        #: the end of the wait they led to. The row's `attempts` count early tries too.
        self._failures: dict[str, tuple[int, datetime]] = {}

    async def _waiting(self) -> Sequence[tuple[str, datetime | None]]:
        """One row for each owner, however many wait: a new event, else the first. A
        deleted workflow or deleting lane stays unsent."""
        async with self._sessions() as session:
            found = await session.execute(
                sa.select(TraceFolder.owner_id, WorkflowRunEvent.next_attempt_at)
                .distinct(TraceFolder.owner_id)
                .join(
                    WorkflowRunEvent,
                    WorkflowRunEvent.workflow_id == TraceFolder.folder_id,
                )
                .join(TraceRun, TraceRun.run_id == WorkflowRunEvent.run_id)
                .where(
                    _TO_SEND,
                    TraceFolder.owner_id.is_not(None),
                    _lane_not_deleting(),
                )
                .order_by(
                    TraceFolder.owner_id,
                    WorkflowRunEvent.next_attempt_at.nulls_first(),
                )
            )
            return [(owner_id, due) for owner_id, due in found.all()]

    async def _send_next(self, owner_id: str) -> None:
        """Send the owner's oldest event with no connection held and keep the answer."""
        async with self._sessions() as session, session.begin():
            found = (
                await session.execute(
                    sa.select(WorkflowRunEvent, TraceRun)
                    .join(TraceRun, TraceRun.run_id == WorkflowRunEvent.run_id)
                    .join(
                        TraceFolder,
                        TraceFolder.folder_id == WorkflowRunEvent.workflow_id,
                    )
                    .where(
                        TraceFolder.owner_id == owner_id,
                        _TO_SEND,
                        # Review note (PR 4964, shown invalid): an in-flight POST is
                        # bounded by STEP_SECONDS (10 s) + ANSWER_SECONDS (300 s),
                        # while DataRemovals waits stopped_at + LAST_TOKEN (3600 s)
                        # before /removals/remove, and retries re-check this guard.
                        _lane_not_deleting(),
                    )
                    .order_by(WorkflowRunEvent.at, WorkflowRunEvent.event_id)
                    .limit(1)
                )
            ).one_or_none()
            if found is None:
                return
            # A time marks each event this call knows of. One that comes during it has
            # none, whatever its `at` says, since two commits can cross.
            await session.execute(
                _others(owner_id, WorkflowRunEvent.next_attempt_at.is_(None)).values(
                    next_attempt_at=self._clock()
                )
            )
        event, run = found
        answer = await self._send(
            EVENTS_PATH,
            {
                "type": "workflow.run.ended",
                "version": 1,
                "id": str(event.event_id),
                "owner": owner_id,
                "workflow": str(event.workflow_id),
                "lane": run.lane,
                "run": run.folder,
                "run_id": str(event.run_id),
                "at": event.at.isoformat(),
                "started_at": run.started_at.isoformat(),
                "ended_at": event.ended_at.isoformat(),
                "attempts": event.attempts + 1,
            },
        )
        await self._keep(owner_id, event, answer)

    async def _keep(
        self, owner_id: str, event: WorkflowRunEvent, answer: Answer
    ) -> None:
        """Write the answer and the wait it leaves the owner's other events, and tell
        open pages."""
        now = self._clock()
        settled = answer.error is None or answer.final
        due = None if settled else self._next_attempt(owner_id, event, now)
        async with self._sessions() as session, session.begin():
            kept = await session.scalar(
                sa.update(WorkflowRunEvent)
                .where(WorkflowRunEvent.event_id == event.event_id, _TO_SEND)
                .values(
                    attempts=event.attempts + 1,
                    next_attempt_at=due,
                    last_error=answer.error,
                    delivered_at=now if answer.error is None else None,
                    refused_at=now if answer.final else None,
                )
                .returning(WorkflowRunEvent.event_id)
                .execution_options(synchronize_session=False)
            )
            if kept is None:  # Deleted, or another worker has its answer.
                return
            # Only times that change are written. An event that came during the call has
            # none, which neither condition picks, so it ends the wait.
            time = WorkflowRunEvent.next_attempt_at
            await session.execute(
                _others(owner_id, time > now if settled else time != due).values(
                    next_attempt_at=due or now
                )
            )
            await notify_refinement(session, event.workflow_id)
        if settled:
            self._failures.pop(owner_id, None)
        if answer.final:
            logger.error(
                "run-end event refused event_id=%s: %s", event.event_id, answer.error
            )

    def _next_attempt(
        self, owner_id: str, event: WorkflowRunEvent, now: datetime
    ) -> datetime:
        """When to try again: a new event's early try keeps the wait it found, and any
        other failure in a row doubles it."""
        failures, wait = self._failures.get(owner_id, (0, now))
        # The oldest can itself be the new event, which knows nothing of the wait.
        found = max(event.next_attempt_at or now, wait)
        if found > now:
            return found
        due = now + timedelta(seconds=DELIVERY_BACKOFF_SECONDS * 2**failures)
        self._failures[owner_id] = failures + 1, due
        return due


def build_run_end_events(
    api: ApiSettings, core_settings: Any, sessions: async_sessionmaker[AsyncSession]
) -> RunEndEvents | None:
    """The sender for the refinement service *api* names. None where it names none, so
    events wait for an address, and on another stack's database, whose worker sends."""
    if not sends_to_refinement(core_settings, api):
        return None
    audience = api.refinement_service_audience
    token = worker_identity(core_settings, audience) if audience else None
    return RunEndEvents(sessions, RefinementSender(api.refinement_service_url, token))


async def wake_due_run_end_events(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Send a lost wake again when the deployment's reconcile finds an event due."""
    async with sessions() as session, session.begin():
        due = await session.scalar(
            sa.select(WorkflowRunEvent.event_id)
            .join(TraceFolder, TraceFolder.folder_id == WorkflowRunEvent.workflow_id)
            .join(TraceRun, TraceRun.run_id == WorkflowRunEvent.run_id)
            .where(
                _TO_SEND,
                TraceFolder.owner_id.is_not(None),
                _lane_not_deleting(),
                sa.or_(
                    WorkflowRunEvent.next_attempt_at.is_(None),
                    WorkflowRunEvent.next_attempt_at <= sa.func.now(),
                ),
            )
            .limit(1)
        )
        if due is None:
            return 0
        await session.execute(
            sa.select(sa.func.pg_notify(QUEUE_CHANNEL, RUN_END_EVENTS_SUBJECT))
        )
    return 1


__all__ = [
    "ANSWER_SECONDS",
    "Answer",
    "Outbox",
    "RefinementSender",
    "RunEndEvents",
    "build_run_end_events",
    "wake_due_run_end_events",
    "worker_identity",
]
