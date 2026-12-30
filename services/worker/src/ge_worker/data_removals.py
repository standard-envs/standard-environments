"""Stop a deleted workflow or a closed account, and on its date remove what this app
and the refinement service hold for it (ADR-0096)."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import (
    DataRemoval,
    IdentityDeletion,
    TraceFolder,
    TraceRun,
    User,
    WorkflowRunEvent,
)
from ge_api.services.data_removals import ACCOUNTS_SINCE, date_removals, wake
from ge_api.services.identity import tombstoned
from ge_api.services.live_changes import notify_refinement
from ge_api.services.traces import close_trace_folder, remove_trace_folder
from ge_api.services.worker_wakes import (
    DATA_REMOVALS_SUBJECT,
    DELIVERY_BACKOFF_SECONDS,
    QUEUE_CHANNEL,
    RUN_END_EVENTS_SUBJECT,
)
from ge_api.settings import ApiSettings
from ge_worker.run_end_events import Answer, Outbox, RefinementSender, worker_identity
from ge_worker.settings import sends_to_refinement

logger = logging.getLogger(__name__)

STOP_PATH = "/removals/stop"
REMOVE_PATH = "/removals/remove"
#: How long a stopped job can still write: the life of its last storage token.
LAST_TOKEN = timedelta(hours=1)
#: What these two calls mean by a status that says something else of an event.
_ERRORS: dict[int | None, str] = {202: "stopping", 409: "not_stopped"}


def _closed(owner: sa.ColumnExpressionArgument[Any]) -> sa.ColumnElement[bool]:
    """Whether the account is closed, and was still open at `ACCOUNTS_SINCE`."""
    before = IdentityDeletion.recorded_at < ACCOUNTS_SINCE
    return sa.and_(tombstoned(owner), ~tombstoned(owner).where(before))


def _stands() -> sa.ColumnElement[bool]:
    """Whether a row's date still holds: a workflow's or lane's always, an account's
    until it is opened again, so closed a second time it needs a new one."""
    owner = DataRemoval.owner_id
    before = IdentityDeletion.recorded_at <= DataRemoval.created_at
    return sa.or_(
        DataRemoval.scope != "account",
        tombstoned(owner).where(before),
        ~sa.exists().where(User.user_id == owner),
    )


def _open() -> sa.Select[tuple[DataRemoval]]:
    """Everything the service has not removed yet."""
    return sa.select(DataRemoval).where(DataRemoval.removed_at.is_(None), _stands())


def _due(row: DataRemoval) -> datetime | None:
    """When the row's next call goes, None for now: its stop at once, its removal on its
    date and once a stopped job can no longer write, neither before a retry's time."""
    times = [row.next_attempt_at]
    if row.stopped_at is not None:
        times += [row.remove_at, row.stopped_at + LAST_TOKEN]
    return max((time for time in times if time is not None), default=None)


class DataRemovals(Outbox[UUID]):
    """Asks for each stop until it is confirmed, and then for the removal."""

    subject = DATA_REMOVALS_SUBJECT

    async def _waiting(self) -> Sequence[tuple[UUID, datetime | None]]:
        """Each open removal, and when its next call goes."""
        # Review, shown invalid: "bound the calls sent at once". 1,000 due together,
        # each answered after 0.2 s by a stand-in, were done in 0.8 s, and a cap needs
        # a measured case (Code rule 12). A closed account is one row in all.
        async with self._sessions() as session:
            return [
                (row.removal_id, _due(row)) for row in await session.scalars(_open())
            ]

    async def _send_next(self, removal_id: UUID) -> None:
        """Send the row's stop or removal with no connection held; keep the answer."""
        async with self._sessions() as session:
            row = await session.get(DataRemoval, removal_id)
        if row is None or row.removed_at is not None:
            return
        due = _due(row)
        if due is not None and due > self._clock():  # Another worker took it further.
            return
        if row.scope == "lane":
            assert row.workflow_id is not None and row.lane is not None
            body = {
                "type": "lane",
                "owner": row.owner_id,
                "workflow": str(row.workflow_id),
                "lane": row.lane,
            }
        elif row.scope == "workflow":
            assert row.workflow_id is not None
            body = {
                "type": "workflow",
                "owner": row.owner_id,
                "workflow": str(row.workflow_id),
            }
        else:
            body = {"type": "account", "owner": row.owner_id}
        path = STOP_PATH if row.stopped_at is None else REMOVE_PATH
        await self._keep(row, await self._send(path, body))

    async def _keep(self, sent: DataRemoval, answer: Answer) -> None:
        """Write how far *sent* came, or why not and when it is asked again."""
        now = self._clock()
        async with self._sessions() as session, session.begin():
            row = await session.get(DataRemoval, sent.removal_id, with_for_update=True)
            if (
                row is None
                or row.removed_at is not None
                or row.stopped_at != sent.stopped_at
            ):
                return  # Another worker has its answer.
            if answer.error is None:
                if row.stopped_at is None:
                    row.stopped_at = now
                    if row.scope == "lane" and row.workflow_id is not None:
                        await notify_refinement(session, row.workflow_id)
                else:
                    deleted_lane = row.lane
                    row.removed_at, row.name, row.lane = now, None, None
                    if row.scope == "lane" and row.workflow_id is not None:
                        if deleted_lane is not None:
                            await session.execute(
                                sa.update(WorkflowRunEvent)
                                .where(
                                    WorkflowRunEvent.workflow_id == row.workflow_id,
                                    WorkflowRunEvent.delivered_at.is_(None),
                                    WorkflowRunEvent.refused_at.is_(None),
                                    sa.exists().where(
                                        TraceRun.run_id == WorkflowRunEvent.run_id,
                                        TraceRun.workflow_id == row.workflow_id,
                                        TraceRun.lane == deleted_lane,
                                    ),
                                )
                                .values(next_attempt_at=None)
                                .execution_options(synchronize_session=False)
                            )
                        await notify_refinement(
                            session, row.workflow_id, evals_of=row.owner_id
                        )
                        await session.execute(
                            sa.select(
                                sa.func.pg_notify(QUEUE_CHANNEL, RUN_END_EVENTS_SUBJECT)
                            )
                        )
                row.attempts, row.next_attempt_at, row.last_error = 0, None, None
                return
            error = _ERRORS.get(answer.status, answer.error)
            if error == "not_stopped":
                row.stopped_at = None
            # Review, shown invalid: "the wait needs a ceiling". It is as long as the
            # calls have been failing, so none is given up, and a ceiling is a cap (Code
            # rule 12). Once the cause is mended the runbook's SQL sends them at once.
            wait = DELIVERY_BACKOFF_SECONDS * 2**row.attempts
            row.next_attempt_at = now + timedelta(seconds=wait)
            row.attempts += 1
            row.last_error = error
        logger.warning("data removal %s asked again: %s", sent.removal_id, error)


def build_data_removals(
    api: ApiSettings, core_settings: Any, sessions: async_sessionmaker[AsyncSession]
) -> DataRemovals | None:
    """The removals at the refinement service *api* names. None where it names none, so
    the rows wait, and on another stack's database: that stack's own worker asks."""
    if not sends_to_refinement(core_settings, api):
        return None
    audience = api.refinement_service_audience
    token = worker_identity(core_settings, audience) if audience else None
    return DataRemovals(sessions, RefinementSender(api.refinement_service_url, token))


async def wake_due_data_removals(
    sessions: async_sessionmaker[AsyncSession],
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> int:
    """Send a lost wake again when the deployment's reconcile finds a removal due."""
    async with sessions() as session, session.begin():
        times = [_due(row) for row in await session.scalars(_open())]
        if not any(due is None or due <= clock() for due in times):
            return 0
        await wake(session)
    return 1


async def date_closed_accounts(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Date the removal of each closed account that has no date yet and close its
    workflows, after taking away the date of each one opened again; how many dated."""
    dated = sa.exists().where(
        DataRemoval.owner_id == User.user_id, DataRemoval.scope == "account"
    )
    closed = sa.select(User.user_id).where(_closed(User.user_id), ~dated)
    async with sessions() as session, session.begin():
        # Review, shown invalid: "an account opened again keeps its workflows shut".
        # They are a live account's then, so they must not go, and the operator who
        # opens it gives them back (`okf/runbooks/workos-identity-lifecycle.md`).
        await session.execute(
            sa.delete(DataRemoval)
            .where(~_stands())
            .execution_options(synchronize_session=False)
        )
        owners = list(await session.scalars(closed))
        await date_removals(
            session,
            [
                {
                    "scope": "account",
                    "owner_id": owner,
                    "workflow_id": None,
                    "name": None,
                }
                for owner in owners
            ],
        )
        for folder in await session.scalars(
            sa.select(TraceFolder)
            .where(_closed(TraceFolder.owner_id))
            .order_by(TraceFolder.folder_id)
            .with_for_update()
        ):
            await close_trace_folder(session, folder)
    return len(owners)


async def remove_kept_workflows(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Remove the traces of each deleted workflow whose date has come, or its closed
    account's, each on its own; how many. The service is asked separately."""
    its_own = sa.and_(
        DataRemoval.scope == "workflow",
        DataRemoval.workflow_id == TraceFolder.folder_id,
    )
    its_row = sa.and_(
        DataRemoval.owner_id == TraceFolder.former_owner_id,
        sa.or_(its_own, DataRemoval.scope == "account"),
    )
    late = (
        sa.select(TraceFolder.folder_id)
        .join(DataRemoval, its_row)
        .where(DataRemoval.remove_at <= sa.func.now(), _stands())
    )
    async with sessions() as session:
        folder_ids = list(await session.scalars(late.order_by(TraceFolder.folder_id)))
    removed = 0
    for folder_id in folder_ids:
        # Asked again under its lock: its account may have been opened since.
        still = late.where(TraceFolder.folder_id == folder_id)
        try:
            async with sessions() as session, session.begin():
                if await session.scalar(still.with_for_update(of=TraceFolder)) is None:
                    continue
                await remove_trace_folder(session, folder_id)
        except Exception:  # noqa: BLE001 -- one workflow never holds up the next
            logger.exception("the traces of workflow %s were not removed", folder_id)
            continue
        removed += 1
    return removed
