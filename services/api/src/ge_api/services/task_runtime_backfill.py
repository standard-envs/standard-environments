"""Offline backfill for immutable task runtime requirements and the promoted
`[metadata] case` key."""

from __future__ import annotations

import asyncio
import tomllib
from dataclasses import dataclass, field, replace
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CanonicalDatasetTask, Task
from ge_api.services.bundles import lock_and_tag_teams, metadata_case_key
from ge_api.services.page_keys import close_task_pages
from ge_api.services.stored_dataset_rounds import ask_task_modes
from ge_api.services.task_runtime import (
    RUNTIME_INDEX_REVISION,
    TaskRuntimeRequirements,
    inspect_task_runtime,
)
from ge_cli_core.repo_manifest import LAUNCHER, task_workflow_tags
from ge_cli_core.team import TEAM_HARNESS
from ge_core.bundle import admission_view
from ge_core.ports.storage import ObjectStorage
from ge_core.task_tree import ManifestPath


@dataclass(slots=True)
class TaskRuntimeBackfillReport:
    """Counters and cursor returned by `backfill_task_runtime`."""

    updated: int = 0
    failures: list[str] = field(default_factory=list)
    last_task_id: UUID | None = None
    page_exhausted: bool = True


def _case_key(root: ManifestPath) -> str | None:
    """`[metadata] case` from the bundle's task.toml, as the indexer promotes it."""
    try:
        raw = tomllib.loads((root / "task.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    metadata = raw.get("metadata")
    return metadata_case_key(metadata) if isinstance(metadata, dict) else None


async def facts_from_storage(
    storage: ObjectStorage, archive_digest: str
) -> tuple[TaskRuntimeRequirements, str | None]:
    """Runtime facts and the case key, from one read of the admission files."""
    async with admission_view(storage, archive_digest) as root:
        return await asyncio.to_thread(_view_facts, root)


def _view_facts(root: ManifestPath) -> tuple[TaskRuntimeRequirements, str | None]:
    """Runtime facts, the case key and workflow tags, from one bundle read."""
    raw = tomllib.loads((root / "task.toml").read_text(encoding="utf-8"))
    runtime = replace(
        inspect_task_runtime(root),
        workflow_tags=tuple(
            task_workflow_tags(
                raw, has_start_sh=(root / LAUNCHER / "start.sh").is_file()
            )
        ),
    )
    return runtime, _case_key(root)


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
    # Review (Codex, PR 1298): a failed row stays stale at the front of this order, and
    # 64 of them would pin the sweep. Production has none to pile up: all 157,150 tasks
    # indexed once and none lacks an archive (2026-10-30). The CLI's first pass reports
    # any that fail now; a real failure class changes this answer.
    query = sa.select(Task).order_by(Task.task_id)
    if after is not None:
        query = query.where(Task.task_id > after)
    if not force:
        query = query.where(
            sa.or_(
                Task.runtime_verifier_environment_mode.is_(None),
                Task.runtime_has_explicit_steps.is_(None),
                Task.runtime_image_references.is_(None),
                Task.runtime_index_revision.is_distinct_from(RUNTIME_INDEX_REVISION),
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

    async def inspect(task: Task) -> tuple[TaskRuntimeRequirements, str | None] | str:
        """One task's runtime facts and case key, or an error line to report."""
        if task.archive_digest is None:
            return f"{task.qualified_name}: no stored bundle"
        try:
            async with semaphore:
                return await facts_from_storage(storage, task.archive_digest)
        except Exception as exc:  # noqa: BLE001 -- continue and report every task
            return f"{task.qualified_name}: {type(exc).__name__}: {exc}"[:300]

    results = await asyncio.gather(*(inspect(task) for task in tasks))
    repairs = [
        task
        for task, result in zip(tasks, results, strict=True)
        if not isinstance(result, str)
        and TEAM_HARNESS in getattr(result[0], "workflow_tags", ())
        and TEAM_HARNESS not in task.tags
    ]
    if repairs:
        await lock_and_tag_teams(session, repairs, tasks=[t.task_id for t in tasks])
    updated_task_ids: list[UUID] = []
    declared = {task.task_id for task in repairs}
    cased: list[UUID] = []
    for task, result in zip(tasks, results, strict=True):
        if isinstance(result, str):
            report.failures.append(result)
            continue
        runtime, case_key = result
        task.runtime_verifier_environment_mode = runtime.verifier_environment_mode
        if bool(task.runtime_has_explicit_steps) != runtime.has_explicit_steps:
            declared.add(task.task_id)
        task.runtime_has_explicit_steps = runtime.has_explicit_steps
        task.runtime_image_references = list(runtime.image_references)
        task.runtime_image_policy = runtime.image_policy
        task.runtime_index_revision = RUNTIME_INDEX_REVISION
        runtime.declared_limits.retain(task)
        # `public_history` reads caseless versions alone, and no trigger watches a case.
        if task.case_key is None and case_key is not None:
            cased.append(task.task_id)
        task.case_key = case_key
        updated_task_ids.append(task.task_id)
        report.updated += 1
    await session.flush()
    if cased:
        await close_task_pages(session, cased)
    await ask_task_modes(session, declared)
    if updated_task_ids:
        from ge_api.services.canonical_task_counts import (
            refresh_canonical_member_readiness,
        )

        await refresh_canonical_member_readiness(session, updated_task_ids)
    report.last_task_id = tasks[-1].task_id if tasks else None
    report.page_exhausted = limit is None or len(tasks) < limit
    return report
