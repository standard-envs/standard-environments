"""Keep what a person deleted for a while, then have it removed for good (ADR-0096)."""

from __future__ import annotations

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


async def date_removals(session: AsyncSession, gone: list[dict[str, Any]]) -> None:
    """Keep each of *gone* until its `remove_at`, else for `KEPT_DAYS`, one dated before
    as it is, and wake the worker, which stops its work, in the caller's transaction."""
    if not gone:
        return
    remove_at = sa.func.now() + timedelta(days=KEPT_DAYS)
    await session.execute(
        pg_insert(DataRemoval)
        .values([{"remove_at": remove_at, **one} for one in gone])
        .on_conflict_do_nothing()
    )
    await wake(session)


async def kept_workflows(session: AsyncSession, owner_id: str) -> list[DataRemoval]:
    """The workflows *owner_id* deleted whose date has not come, the last one first."""
    return list(
        await session.scalars(
            sa.select(DataRemoval)
            .where(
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
