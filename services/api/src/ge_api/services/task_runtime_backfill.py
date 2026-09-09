"""Offline backfill for immutable task runtime requirements."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CanonicalDatasetTask, Task
from ge_api.services.task_runtime import (
    COMPOSE_FILES,
    TaskRuntimeRequirements,
    inspect_task_runtime,
    inspect_task_runtime_files,
)
from ge_core.bundle import materialise_bundle
from ge_core.layer_manifest import decode_layer_manifest
from ge_core.ports.storage import ObjectStorage


@dataclass(slots=True)
class TaskRuntimeBackfillReport:
    updated: int = 0
    failures: list[str] = field(default_factory=list)
    last_task_id: UUID | None = None
    page_exhausted: bool = True


async def runtime_from_storage(
    storage: ObjectStorage, archive_digest: str, bundle_root: Path
) -> TaskRuntimeRequirements:
    if await storage.get_prefix(archive_digest, 1) != b"{":
        root = await materialise_bundle(storage, archive_digest, bundle_root)
        return inspect_task_runtime(root)
    raw = await storage.get_bytes(archive_digest)
    entries = decode_layer_manifest(raw)
    wanted = {"task.toml", "tests/Dockerfile", "environment/Dockerfile", *COMPOSE_FILES}
    selected = {
        entry.path: entry.digest
        for entry in entries
        if entry.path in wanted and entry.digest is not None
    }
    task_digest = selected.get("task.toml")
    if task_digest is None:
        raise ValueError("layered task bundle has no task.toml")
    task_toml = (await storage.get_bytes(task_digest)).decode("utf-8")
    dockerfiles = [
        (await storage.get_bytes(digest)).decode("utf-8")
        for path, digest in selected.items()
        if path.endswith("Dockerfile")
    ]
    compose_files = [
        (await storage.get_bytes(digest)).decode("utf-8")
        for path, digest in selected.items()
        if path in COMPOSE_FILES
    ]
    result = inspect_task_runtime_files(task_toml, dockerfiles, compose_files)
    if result.image_policy == "on_demand":
        root = await materialise_bundle(storage, archive_digest, bundle_root)
        return inspect_task_runtime(root)
    return result


async def backfill_task_runtime(
    session: AsyncSession,
    storage: ObjectStorage,
    bundle_root: Path,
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
                return await runtime_from_storage(
                    storage, task.archive_digest, bundle_root
                )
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
