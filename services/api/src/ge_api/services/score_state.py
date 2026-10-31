"""Whether stored scores are current. One family's change projects before its
transaction commits, so a queue row a reader can see is a bulk change or a migration's
waiting for the drain (updating), or one whose projection failed (stale)."""

from collections.abc import Sequence
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.tables import ScoreRefreshQueue, Task


async def family_states(
    session: AsyncSession, task_ids: Sequence[UUID]
) -> dict[UUID, tuple[bool, bool]]:
    """Per task: a queued change not yet projected (updating), a failed projection
    (stale). Callers read it before the scores it labels."""
    # Review finding (PR 1140, a private run sets a public page's banner) is edge: the
    # queue is per family, so the banner says only that the family has a change still
    # waiting, never whose run or its score.
    family = sa.and_(
        ScoreRefreshQueue.task_org == Task.org,
        ScoreRefreshQueue.task_name == Task.name,
    )
    rows = await session.execute(
        sa.select(
            Task.task_id,
            sa.exists().where(family, ScoreRefreshQueue.failed_at.is_(None)),
            sa.exists().where(family, ScoreRefreshQueue.failed_at.is_not(None)),
        ).where(Task.task_id == sa.any_(uuid_array(task_ids)))
    )
    return {task_id: (is_queued, stale) for task_id, is_queued, stale in rows}


async def scores_state(
    session: AsyncSession, task_ids: Sequence[UUID]
) -> tuple[bool, bool]:
    """Whether any of these tasks' scores are updating, and whether any are stale."""
    states = (await family_states(session, task_ids)).values()
    return any(q for q, _ in states), any(s for _, s in states)
