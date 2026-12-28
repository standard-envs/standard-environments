"""Keep what a person deleted for a while, then have it removed for good (ADR-0096)."""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import DataRemoval
from ge_api.services.worker_wakes import DATA_REMOVALS_SUBJECT, QUEUE_CHANNEL

#: How long a deleted workflow or a closed account is kept. The guide says it too.
KEPT_DAYS = 30
#: The release's day. An account closed before it is left as it is, since the guide then
#: said that closing one does not delete its workflows.
ACCOUNTS_SINCE = datetime(2026, 12, 25, tzinfo=UTC)
#: Sentence shown when an owner targets a lane whose service cleanup is still open.
LANE_DELETING = "This lane is being deleted. Try again once cleanup finishes."


async def date_removals(session: AsyncSession, gone: list[dict[str, Any]]) -> None:
    """Keep each of *gone* for `KEPT_DAYS`, one dated before as it is, and wake the
    worker, which stops its work now, in the caller's transaction."""
    if not gone:
        return
    remove_at = sa.func.now() + timedelta(days=KEPT_DAYS)
    await session.execute(
        pg_insert(DataRemoval)
        .values(
            [
                {
                    "scope": "account"
                    if one.get("workflow_id") is None
                    else "workflow",
                    "lane": None,
                    **one,
                    "remove_at": remove_at,
                }
                for one in gone
            ]
        )
        .on_conflict_do_nothing()
    )
    await wake(session)


async def date_lane_removal(
    session: AsyncSession, owner_id: str, workflow_id: UUID, lane: str
) -> None:
    """Queue immediate service stop and removal for one lane and wake the worker."""
    await session.execute(
        pg_insert(DataRemoval)
        .values(
            scope="lane",
            owner_id=owner_id,
            workflow_id=workflow_id,
            lane=lane,
            name=None,
            remove_at=sa.func.now(),
        )
        .on_conflict_do_nothing(
            index_elements=[
                DataRemoval.owner_id,
                DataRemoval.workflow_id,
                DataRemoval.lane,
            ],
            index_where=sa.and_(
                DataRemoval.scope == "lane", DataRemoval.removed_at.is_(None)
            ),
        )
    )
    await wake(session)


async def open_lane_removals_by_workflow(
    session: AsyncSession, workflow_ids: Collection[UUID]
) -> dict[UUID, set[str]]:
    """Open lane removals keyed by workflow ID in one query."""
    if not workflow_ids:
        return {}
    rows = await session.execute(
        sa.select(DataRemoval.workflow_id, DataRemoval.lane).where(
            DataRemoval.scope == "lane",
            DataRemoval.workflow_id.in_(workflow_ids),
            DataRemoval.removed_at.is_(None),
            DataRemoval.lane.is_not(None),
        )
    )
    found: dict[UUID, set[str]] = {}
    for workflow_id, lane in rows:
        if workflow_id is not None and lane is not None:
            found.setdefault(workflow_id, set()).add(lane)
    return found


async def open_lane_removals(session: AsyncSession, workflow_id: UUID) -> set[str]:
    """Lanes of *workflow_id* with an open removal waiting at the refinement service."""
    return (await open_lane_removals_by_workflow(session, (workflow_id,))).get(
        workflow_id, set()
    )


async def has_open_lane_removal(
    session: AsyncSession, workflow_id: UUID, lane: str
) -> bool:
    """Whether *lane* of *workflow_id* has an open removal waiting at the service."""
    if not lane:
        return False
    found = await session.scalar(
        sa.select(DataRemoval.removal_id)
        .where(
            DataRemoval.scope == "lane",
            DataRemoval.workflow_id == workflow_id,
            DataRemoval.lane == lane,
            DataRemoval.removed_at.is_(None),
        )
        .limit(1)
    )
    return found is not None


async def has_blocking_lane_removal(
    session: AsyncSession,
    workflow_id: UUID,
    lanes: Collection[str] = (),
    *,
    workflow_wide: bool = False,
) -> bool:
    """Whether *workflow_id* has an open lane removal blocking *lanes* (or any lane
    when *workflow_wide* is True, as for lane-less Master actions and jobs)."""
    wanted = {lane for lane in lanes if lane}
    if not workflow_wide and not wanted:
        return False
    deleting = await open_lane_removals(session, workflow_id)
    if workflow_wide:
        return bool(deleting)
    return bool(deleting.intersection(wanted))


async def kept_workflows(session: AsyncSession, owner_id: str) -> list[DataRemoval]:
    """The workflows *owner_id* deleted whose date has not come, the last one first."""
    return list(
        await session.scalars(
            sa.select(DataRemoval)
            .where(
                DataRemoval.scope == "workflow",
                DataRemoval.owner_id == owner_id,
                DataRemoval.workflow_id.is_not(None),
                DataRemoval.remove_at > sa.func.now(),
            )
            .order_by(DataRemoval.created_at.desc(), DataRemoval.workflow_id)
        )
    )


async def remove_now(session: AsyncSession, owner_id: str, workflow_id: UUID) -> bool:
    """Bring the removal of a workflow *owner_id* deleted forward to now, in the
    caller's transaction; False when they have none such to remove."""
    dated = await session.scalar(
        sa.update(DataRemoval)
        .where(
            DataRemoval.scope == "workflow",
            DataRemoval.owner_id == owner_id,
            DataRemoval.workflow_id == workflow_id,
            DataRemoval.removed_at.is_(None),
        )
        .values(
            remove_at=sa.func.least(DataRemoval.remove_at, sa.func.now()),
            # Asked for now, so not after the wait of calls that failed before.
            next_attempt_at=None,
            attempts=0,
        )
        .returning(DataRemoval.removal_id)
        .execution_options(synchronize_session=False)
    )
    if dated is None:
        return False
    await wake(session)
    return True


async def wake(session: AsyncSession) -> None:
    """Have the worker read the dates again once the caller commits."""
    await session.execute(
        sa.select(sa.func.pg_notify(QUEUE_CHANNEL, DATA_REMOVALS_SUBJECT))
    )
