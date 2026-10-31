"""Task API responses: taxonomy, run readiness and fork origin, attached in batches."""

from collections.abc import Iterable, Sequence
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Task,
    TaskTaxonomyAssignment,
    TaskTaxonomyRegistryTerm,
)
from ge_api.schemas import TaskRead, TaskTaxonomyAssignmentRead
from ge_api.services.run_admission import run_readiness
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


async def attach_run_readiness(
    session: AsyncSession, tasks: Sequence[Task], reads: Sequence[TaskRead]
) -> None:
    """Fill each read's `run_readiness` from its task row, in one batch."""
    readiness = await run_readiness(session, tasks)
    for read in reads:
        read.run_readiness = readiness[read.task_id]


async def attach_source_benchmark(
    session: AsyncSession, reads: Sequence[TaskRead]
) -> None:
    """Set each fork's `source_benchmark` to the nearest publication up its lineage, in
    one query. A task in several takes the newest, as `current_publication_ids` does."""
    parents = {read.forked_from_digest for read in reads if read.forked_from_digest}
    if not parents:
        return
    ancestor = aliased(Task)
    # A deleted middle fork ends the walk, so its descendants show no benchmark. That
    # takes a fork of a fork and a delete; keeping the name would mean storing it.
    lineage = (
        sa.select(
            Task.digest.label("seed"),
            Task.task_id,
            Task.forked_from_digest,
            sa.literal(0).label("depth"),
        )
        .where(Task.digest.in_(parents))
        .cte("fork_lineage", recursive=True)
    )
    lineage = lineage.union_all(
        sa.select(
            lineage.c.seed,
            ancestor.task_id,
            ancestor.forked_from_digest,
            lineage.c.depth + 1,
        ).where(ancestor.digest == lineage.c.forked_from_digest)
    )
    # Every publication counts, not only the current one: a re-publish that drops a
    # task leaves its forks' origin alone (11 forks held such a parent, 2026-10-31).
    rows = await session.execute(
        sa.select(lineage.c.seed, CanonicalDatasetPublication.name)
        .select_from(lineage)
        .join(CanonicalDatasetTask, CanonicalDatasetTask.task_id == lineage.c.task_id)
        .join(
            CanonicalDatasetPublication,
            CanonicalDatasetPublication.dataset_id == CanonicalDatasetTask.dataset_id,
        )
        .distinct(lineage.c.seed)
        .order_by(
            lineage.c.seed,
            lineage.c.depth,
            CanonicalDatasetPublication.created_at.desc(),
            CanonicalDatasetPublication.dataset_id.desc(),
        )
    )
    names = dict(rows.tuples().all())
    for read in reads:
        if read.forked_from_digest is not None:
            read.source_benchmark = names.get(read.forked_from_digest)


async def task_reads(
    session: AsyncSession,
    tasks: Iterable[Task],
) -> list[TaskRead]:
    """Serialize task rows with their taxonomy, run readiness and fork origin."""
    rows = list(tasks)
    reads = [TaskRead.model_validate(task) for task in rows]
    await attach_task_taxonomy(session, reads)
    await attach_run_readiness(session, rows, reads)
    await attach_source_benchmark(session, reads)
    return reads


async def task_read(session: AsyncSession, task: Task) -> TaskRead:
    """Serialize one task with controlled taxonomy assignments."""
    return (await task_reads(session, (task,)))[0]


__all__ = [
    "attach_run_readiness",
    "attach_source_benchmark",
    "attach_task_taxonomy",
    "task_read",
    "task_reads",
]
