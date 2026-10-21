"""Whether stored scores are current: a task family still queued for projection is
updating, and one whose last projection failed is stale."""

from collections.abc import Sequence
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.tables import ScoreRefreshQueue, ScoreRefreshState, Task


async def family_states(
    session: AsyncSession, task_ids: Sequence[UUID]
) -> dict[UUID, tuple[bool, bool]]:
    """Per task: queued for projection (updating), last projection failed (stale). Read
    before the scores it labels, so a projection landing mid-read shows as updating."""
    # Review finding (PR 1140, a private run sets a public page's banner) is edge: the
    # queue is per family because a projection rebuilds the whole family, so the banner
    # says only that the family changed seconds ago, never whose run or its score.
    queued = sa.and_(
        ScoreRefreshQueue.task_org == Task.org,
        ScoreRefreshQueue.task_name == Task.name,
    )
    failed = sa.and_(
        ScoreRefreshState.task_org == Task.org,
        ScoreRefreshState.task_name == Task.name,
        ScoreRefreshState.failed_at.is_not(None),
    )
    rows = await session.execute(
        sa.select(
            Task.task_id, sa.exists().where(queued), sa.exists().where(failed)
        ).where(Task.task_id == sa.any_(uuid_array(task_ids)))
    )
    return {task_id: (is_queued, stale) for task_id, is_queued, stale in rows}


async def scores_state(
    session: AsyncSession, task_ids: Sequence[UUID]
) -> tuple[bool, bool]:
    """Whether any of these tasks' scores are updating, and whether any are stale."""
    states = (await family_states(session, task_ids)).values()
    return any(q for q, _ in states), any(s for _, s in states)
