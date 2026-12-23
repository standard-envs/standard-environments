"""Deliver each workflow's run-ended events to the refinement service (ADR-0093)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, NamedTuple

import httpx
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import TraceFolder, TraceRun, WorkflowRunEvent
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

logger = logging.getLogger(__name__)

#: Cloud Run's own default request timeout ("5 minutes (300 seconds)", its
#: configuring/request-timeout page, read 2026-12-23): no answer comes after it.
ANSWER_SECONDS = 300.0
EVENTS_PATH = "/events/runs"
_TO_SEND = sa.and_(
    WorkflowRunEvent.delivered_at.is_(None), WorkflowRunEvent.refused_at.is_(None)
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
            _ERRORS.get(reply.status_code, "error"), reply.status_code in _FINAL
        )


def worker_identity(core_settings: Any, audience: str) -> Callable[[], Awaitable[str]]:
    """Google's identity token of the Batch worker account for *audience*, naming its
    email. The ambient account is the API's, whose events the service refuses."""
    credentials: Any = None

    async def token() -> str:
        """The token held, or a new one once it runs out."""
        nonlocal credentials
        from google.auth.impersonated_credentials import IDTokenCredentials
        from google.auth.transport.requests import Request

        from ge_core.adapters.factory import gcp_worker_credentials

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


class RunEndEvents:
    """Sends each owner's events oldest first, one at a time, and the owners side by
    side, so a slow or failing answer to one owner holds up nobody else."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        send: Callable[[str, dict[str, Any]], Awaitable[Answer]],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Read events from *sessions* and give them to *send*."""
        self._sessions = sessions
        self._send = send
        self._clock = clock
        #: Failures in a row by owner, from 0 in a new worker (ADR-0093 decision 7). Not
        #: the row's `attempts`, which count the early tries that new events cause too.
        self._failures: dict[str, int] = {}
        self._sending: dict[str, asyncio.Task[None]] = {}

    async def run(self, stop: asyncio.Event) -> None:
        """Send what is due at the start, on a wake and at the next event's time; the
        calls still open at *stop* are left, and sent again with the same id."""
        backoff = FIRST_BACKOFF_SECONDS
        with worker_wakes.subscription((RUN_END_EVENTS_SUBJECT,)) as changed:
            try:
                while not stop.is_set():
                    changed.clear()
                    try:
                        delay = await self._start_due(changed, stop)
                    except Exception:  # noqa: BLE001 -- the events stay for a retry
                        logger.exception("run-end events could not be read")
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
        """Start on every owner with an event due and none being sent; the seconds to
        the next one's time, None when nothing waits for a time."""
        async with self._sessions() as session:
            waiting = (
                await session.execute(
                    sa.select(TraceFolder.owner_id, WorkflowRunEvent.next_attempt_at)
                    .join(
                        WorkflowRunEvent,
                        WorkflowRunEvent.workflow_id == TraceFolder.folder_id,
                    )
                    .where(_TO_SEND)
                )
            ).all()
        now = self._clock()
        later = []
        for owner_id, due in waiting:
            if owner_id in self._sending:
                continue
            if due is not None and due > now:
                later.append((due - now).total_seconds())
                continue
            task = asyncio.create_task(self._send_one(owner_id, stop))
            self._sending[owner_id] = task
            task.add_done_callback(partial(self._done, owner_id, changed))
        return min(later, default=None)

    def _done(self, owner_id: str, changed: asyncio.Event, _task: object) -> None:
        """Have the next pass send this owner's next event, or read when it is due."""
        del self._sending[owner_id]
        changed.set()

    async def _send_one(self, owner_id: str, stop: asyncio.Event) -> None:
        """Send the owner's oldest event; rest after a database error."""
        try:
            await self._send_oldest(owner_id)
        except Exception:  # noqa: BLE001 -- the event stays for a retry
            logger.exception("run-end event not sent owner=%s", owner_id)
            await rest(stop, LAST_BACKOFF_SECONDS)

    async def _send_oldest(self, owner_id: str) -> None:
        """Send the owner's oldest event with no connection held and keep the answer."""
        theirs = sa.and_(TraceFolder.owner_id == owner_id, _TO_SEND)
        async with self._sessions() as session:
            found = (
                await session.execute(
                    sa.select(WorkflowRunEvent, TraceRun)
                    .join(TraceRun, TraceRun.run_id == WorkflowRunEvent.run_id)
                    .join(
                        TraceFolder,
                        TraceFolder.folder_id == WorkflowRunEvent.workflow_id,
                    )
                    .where(theirs)
                    .order_by(WorkflowRunEvent.at, WorkflowRunEvent.event_id)
                    .limit(1)
                )
            ).one_or_none()
            if found is None:
                return
            newest = await session.scalar(
                sa.select(WorkflowRunEvent.at)
                .join(
                    TraceFolder, TraceFolder.folder_id == WorkflowRunEvent.workflow_id
                )
                .where(theirs)
                .order_by(WorkflowRunEvent.at.desc())
                .limit(1)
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
        await self._keep(owner_id, event, answer, seen=newest or event.at)

    async def _keep(
        self, owner_id: str, event: WorkflowRunEvent, answer: Answer, *, seen: datetime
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
            # An event that came during the call keeps its NULL, so it ends the wait.
            await session.execute(
                sa.update(WorkflowRunEvent)
                .where(
                    WorkflowRunEvent.workflow_id == TraceFolder.folder_id,
                    TraceFolder.owner_id == owner_id,
                    _TO_SEND,
                    WorkflowRunEvent.at <= seen,
                )
                .values(next_attempt_at=due)
                .execution_options(synchronize_session=False)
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
        if event.next_attempt_at is not None and event.next_attempt_at > now:
            return event.next_attempt_at
        failures = self._failures.get(owner_id, 0)
        self._failures[owner_id] = failures + 1
        return now + timedelta(seconds=DELIVERY_BACKOFF_SECONDS * 2**failures)


def build_run_end_events(
    api: ApiSettings, core_settings: Any, sessions: async_sessionmaker[AsyncSession]
) -> RunEndEvents | None:
    """The sender for the refinement service *api* names; None where it names none, so
    events are kept and wait for an address."""
    if not api.refinement_service_url:
        return None
    audience = api.refinement_service_audience
    token = worker_identity(core_settings, audience) if audience else None
    return RunEndEvents(sessions, RefinementSender(api.refinement_service_url, token))


async def wake_due_run_end_events(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Send a lost wake again when the deployment's reconcile finds an event due."""
    async with sessions() as session, session.begin():
        due = await session.scalar(
            sa.select(WorkflowRunEvent.event_id)
            .where(
                _TO_SEND,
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
    "RefinementSender",
    "RunEndEvents",
    "build_run_end_events",
    "wake_due_run_end_events",
    "worker_identity",
]
