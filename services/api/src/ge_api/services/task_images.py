"""Per-version image bindings: which stored images a task version runs on."""

from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import EnvironmentImage, TaskEnvironmentImage


async def inherit_image_bindings(
    session: AsyncSession,
    source_task_id: UUID,
    target_task_id: UUID,
    *,
    references: Sequence[str] | None = None,
) -> None:
    """Bind the target to the source's images; the image rows themselves are shared.
    Bindings are per task version, so a copy without them resolves no images."""
    query = sa.select(
        sa.literal(target_task_id, sa.Uuid),
        TaskEnvironmentImage.image_id,
        TaskEnvironmentImage.role,
    ).where(TaskEnvironmentImage.task_id == source_task_id)
    if references is not None:
        query = query.join(
            EnvironmentImage,
            EnvironmentImage.image_id == TaskEnvironmentImage.image_id,
        ).where(EnvironmentImage.reference.in_(list(references)))
    await session.execute(
        sa.insert(TaskEnvironmentImage).from_select(
            ["task_id", "image_id", "role"], query
        )
    )
