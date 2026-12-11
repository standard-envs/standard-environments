"""Import-time declarations and launch-time immutable review context."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import RepoBenchmark, RepoImport, RepoImportTask, Task
from ge_cli_core.human_review import (
    MachineResultRole,
    ReviewSettings,
    resolve_human_review,
    resolve_machine_result_role,
)


@dataclass(frozen=True)
class ReviewBinding:
    """The contextual human contract and independently declared machine measure role."""

    snapshot: dict[str, Any] | None
    machine_result_role: MachineResultRole


def review_binding(
    metadata: Mapping[str, object], task_digest: str, imported: RepoImport | None = None
) -> ReviewBinding:
    """Resolve captured declarations without reading a mutable repository head."""
    settings = (
        ReviewSettings.model_validate(imported.review_settings)
        if imported is not None and imported.review_settings is not None
        else None
    )
    # Outside its import a task has no repository defaults, so it runs unreviewed.
    unresolved = imported is None
    effective = resolve_human_review(
        metadata, settings, allow_unresolved_review_defaults=unresolved
    )
    role = resolve_machine_result_role(
        metadata, settings, allow_unresolved_review_defaults=unresolved
    )
    if effective is None:
        return ReviewBinding(None, role)
    snapshot: dict[str, Any] = {
        "contract": effective.normalized_json(),
        "digest": effective.digest(),
        "executed_task_digest": task_digest,
    }
    if imported is not None:
        snapshot.update(
            import_id=str(imported.import_id),
            source_commit=imported.commit_sha,
            manifest_path=imported.manifest_path,
            manifest_digest=imported.manifest_digest,
        )
    return ReviewBinding(snapshot, role)


async def launch_review_bindings(
    session: AsyncSession, benchmark_id: UUID | None, tasks: Sequence[Task]
) -> dict[UUID, ReviewBinding]:
    """Bind the locked benchmark import to its selected immutable versions."""
    imported_by_task: dict[UUID, RepoImportTask] = {}
    if benchmark_id is not None:
        rows = await session.execute(
            sa.select(RepoImportTask)
            .join(RepoImport, RepoImport.import_id == RepoImportTask.import_id)
            .join(RepoBenchmark, RepoBenchmark.import_id == RepoImport.import_id)
            .where(
                RepoBenchmark.benchmark_id == benchmark_id,
                RepoImport.state == "done",
                RepoImportTask.state == "done",
                RepoImportTask.task_id.in_([task.task_id for task in tasks]),
            )
        )
        imported_by_task = {
            row.task_id: row for row in rows.scalars().all() if row.task_id is not None
        }
    return {
        task.task_id: (
            ReviewBinding(
                deepcopy(imported_by_task[task.task_id].review_snapshot),
                imported_by_task[task.task_id].machine_result_role,
            )
            if task.task_id in imported_by_task
            else review_binding(task.review_metadata or {}, task.digest)
        )
        for task in tasks
    }


def executed_review_snapshot(
    snapshot: dict[str, Any] | None, executed_digest: str
) -> dict[str, Any] | None:
    """Freeze the executed draft or task digest without mutating the import snapshot."""
    if snapshot is None:
        return None
    frozen = deepcopy(snapshot)
    frozen["executed_task_digest"] = executed_digest
    return frozen
