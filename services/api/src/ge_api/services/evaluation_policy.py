"""Quality membership excludes tasks whose outputs await human preference."""

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.tables import Task
from ge_core.evaluation import EvaluationMode


def quality_task(task: type[Task] = Task) -> sa.ColumnElement[bool]:
    """Whether an immutable task belongs in numeric quality comparisons."""
    return task.evaluation_mode == EvaluationMode.SCORED.value


async def quality_members(
    session: AsyncSession, members: dict[str, str]
) -> dict[str, str]:
    """Filter quality membership while preserving benchmark and run inventories."""
    if not members:
        return {}
    human_ids = set(
        await session.scalars(
            sa.select(Task.task_id).where(
                Task.task_id == sa.any_(uuid_array(UUID(key) for key in members)),
                ~quality_task(),
            )
        )
    )
    return {key: value for key, value in members.items() if UUID(key) not in human_ids}
