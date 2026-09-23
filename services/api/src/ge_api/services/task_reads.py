"""Explicit taxonomy projection for task API responses."""

from collections.abc import Iterable, Sequence
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task, TaskTaxonomyAssignment, TaskTaxonomyRegistryTerm
from ge_api.schemas import TaskRead, TaskTaxonomyAssignmentRead
from ge_core.task_taxonomy import TAXONOMY_REGISTRY, TaxonomyAxis


async def attach_task_taxonomy[TaskReadT: TaskRead](
    session: AsyncSession,
    reads: Sequence[TaskReadT],
) -> Sequence[TaskReadT]:
    """Populate controlled assignments without ORM lazy loading."""
    if not reads:
        return reads
    by_task: dict[UUID, dict[str, list[TaskTaxonomyAssignmentRead]]] = {
        row.task_id: {axis.value: [] for axis in TaxonomyAxis} for row in reads
    }
    rows = await session.execute(
        sa.select(
            TaskTaxonomyAssignment.task_id,
            TaskTaxonomyAssignment.axis,
            TaskTaxonomyAssignment.term_key,
            TaskTaxonomyRegistryTerm.label,
            TaskTaxonomyAssignment.is_primary,
            TaskTaxonomyAssignment.confidence,
        )
        .join(
            TaskTaxonomyRegistryTerm,
            sa.and_(
                TaskTaxonomyRegistryTerm.taxonomy_version
                == TaskTaxonomyAssignment.taxonomy_version,
                TaskTaxonomyRegistryTerm.axis == TaskTaxonomyAssignment.axis,
                TaskTaxonomyRegistryTerm.term_key == TaskTaxonomyAssignment.term_key,
            ),
        )
        .where(
            TaskTaxonomyAssignment.task_id.in_(by_task),
            TaskTaxonomyAssignment.taxonomy_version == TAXONOMY_REGISTRY.version,
        )
        .order_by(
            TaskTaxonomyAssignment.task_id,
            TaskTaxonomyAssignment.axis,
            TaskTaxonomyAssignment.is_primary.desc(),
            TaskTaxonomyRegistryTerm.sort_order,
        )
    )
    for task_id, axis, key, label, primary, confidence in rows:
        by_task[task_id][axis].append(
            TaskTaxonomyAssignmentRead(
                key=key,
                label=label,
                primary=primary,
                confidence=confidence,
            )
        )
    for read in reads:
        projected = by_task[read.task_id]
        read.domains = projected[TaxonomyAxis.DOMAIN.value]
        read.capabilities = projected[TaxonomyAxis.CAPABILITY.value]
        read.environments = projected[TaxonomyAxis.ENVIRONMENT.value]
    return reads


async def task_reads(
    session: AsyncSession,
    tasks: Iterable[Task],
) -> list[TaskRead]:
    """Serialize task rows and attach controlled taxonomy in one query."""
    reads = [TaskRead.model_validate(task) for task in tasks]
    await attach_task_taxonomy(session, reads)
    return reads


async def task_read(session: AsyncSession, task: Task) -> TaskRead:
    """Serialize one task with controlled taxonomy assignments."""
    return (await task_reads(session, (task,)))[0]


__all__ = ["attach_task_taxonomy", "task_read", "task_reads"]
