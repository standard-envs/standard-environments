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
    TaskRuntimeRequirements,
    inspect_task_runtime,
    inspect_task_runtime_files,
)
from ge_core.bundle import materialise_bundle
from ge_core.layer_manifest import LayerManifestError, decode_layer_manifest
from ge_core.ports.storage import ObjectStorage


@dataclass(slots=True)
class TaskRuntimeBackfillReport:
    updated: int = 0
    failures: list[str] = field(default_factory=list)


async def _runtime_from_storage(
    storage: ObjectStorage, archive_digest: str, bundle_root: Path
) -> TaskRuntimeRequirements:
    raw = await storage.get_bytes(archive_digest)
    try:
        entries = decode_layer_manifest(raw)
    except LayerManifestError:
        root = await materialise_bundle(storage, archive_digest, bundle_root)
        return inspect_task_runtime(root)
    selected = {
        entry.path: entry.digest
        for entry in entries
        if entry.path in {"task.toml", "tests/Dockerfile", "environment/Dockerfile"}
        and entry.digest is not None
    }
    task_digest = selected.get("task.toml")
    if task_digest is None:
        raise ValueError("layered task bundle has no task.toml")
    task_toml = (await storage.get_bytes(task_digest)).decode("utf-8")
    dockerfiles = [
        (await storage.get_bytes(digest)).decode("utf-8")
        for path, digest in selected.items()
        if path != "task.toml"
    ]
    return inspect_task_runtime_files(task_toml, dockerfiles)


async def backfill_task_runtime(
    session: AsyncSession,
    storage: ObjectStorage,
    bundle_root: Path,
    *,
    limit: int | None = None,
    dataset_id: UUID | None = None,
    concurrency: int = 8,
) -> TaskRuntimeBackfillReport:
    """Populate missing runtime facts outside the HTTP admission path."""
    query = (
        sa.select(Task)
        .where(
            sa.or_(
                Task.runtime_verifier_environment_mode.is_(None),
                Task.runtime_has_explicit_steps.is_(None),
                Task.runtime_image_references.is_(None),
            )
        )
        .order_by(Task.created_at, Task.task_id)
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
                return await _runtime_from_storage(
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
        report.updated += 1
    await session.flush()
    return report
