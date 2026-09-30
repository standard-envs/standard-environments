"""Offline backfill for immutable task runtime requirements."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CanonicalDatasetTask, Task
from ge_api.services.task_runtime import TaskRuntimeRequirements, inspect_task_runtime
from ge_core.bundle import admission_view
from ge_core.ports.storage import ObjectStorage


@dataclass(slots=True)
class TaskRuntimeBackfillReport:
    updated: int = 0
    failures: list[str] = field(default_factory=list)
    last_task_id: UUID | None = None
    page_exhausted: bool = True


async def runtime_from_storage(
    storage: ObjectStorage, archive_digest: str
) -> TaskRuntimeRequirements:
    """Runtime facts from the admission files alone, source builds included."""
    async with admission_view(storage, archive_digest) as root:
        return inspect_task_runtime(root)


async def backfill_task_runtime(
    session: AsyncSession,
    storage: ObjectStorage,
    *,
    limit: int | None = None,
    dataset_id: UUID | None = None,
    concurrency: int = 8,
    force: bool = False,
    after: UUID | None = None,
) -> TaskRuntimeBackfillReport:
    """Populate missing runtime facts outside the HTTP admission path.
    `force` re-inspects indexed tasks too (the indexer learned a new source)."""
    query = sa.select(Task).order_by(Task.task_id)
    if after is not None:
        query = query.where(Task.task_id > after)
    if not force:
        query = query.where(
            sa.or_(
                Task.runtime_verifier_environment_mode.is_(None),
                Task.runtime_has_explicit_steps.is_(None),
                Task.runtime_image_references.is_(None),
            )
        )
    if dataset_id is not None:
        query = query.where(
            Task.task_id.in_(
                sa.select(CanonicalDatasetTask.task_id).where(
                    CanonicalDatasetTask.dataset_id == dataset_id
                )
            )
        )
    if limit is not None:
        query = query.limit(limit)
    tasks = list(await session.scalars(query))
    report = TaskRuntimeBackfillReport()
    semaphore = asyncio.Semaphore(concurrency)

    async def inspect(task: Task) -> TaskRuntimeRequirements | str:
        if task.archive_digest is None:
            return f"{task.qualified_name}: no stored bundle"
        try:
            async with semaphore:
                return await runtime_from_storage(storage, task.archive_digest)
        except Exception as exc:  # noqa: BLE001 -- continue and report every task
            return f"{task.qualified_name}: {type(exc).__name__}: {exc}"[:300]

    results = await asyncio.gather(*(inspect(task) for task in tasks))
    for task, result in zip(tasks, results, strict=True):
        if isinstance(result, str):
            report.failures.append(result)
            continue
        task.runtime_verifier_environment_mode = result.verifier_environment_mode
        task.runtime_has_explicit_steps = result.has_explicit_steps
        task.runtime_image_references = list(result.image_references)
        task.runtime_image_policy = result.image_policy
        report.updated += 1
    await session.flush()
    report.last_task_id = tasks[-1].task_id if tasks else None
    report.page_exhausted = limit is None or len(tasks) < limit
    return report
