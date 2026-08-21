"""Side-effect-free authoring projection for one visible immutable task."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path, PurePosixPath
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task, ValidityGateResult
from ge_api.services.authoring import (
    MAX_FILE_BYTES,
    MAX_MANIFEST_BYTES,
    MAX_TREE_ENTRIES,
    AuthoringNotFound,
    AuthoringStorageUnavailable,
    AuthoringValidationError,
)
from ge_api.services.authoring_criteria import (
    CriteriaProjection,
    project_criteria_sources,
)
from ge_api.services.bundles import harbor_content_digest
from ge_api.services.gate import materialise_bundle
from ge_api.services.visibility import may_edit, visible_to
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage


@dataclass(frozen=True, slots=True)
class TaskWorkspace:
    task: Task
    validity_gate: ValidityGateResult | None
    instruction: str
    criteria: CriteriaProjection
    can_edit: bool


def _read_text(path: Path, *, label: str) -> str:
    if path.is_symlink() or not path.is_file():
        raise AuthoringValidationError(f"task bundle has no regular {label}")
    try:
        size = path.stat().st_size
        if size > MAX_FILE_BYTES:
            raise AuthoringValidationError(f"task {label} exceeds 2 MiB")
        raw = path.read_bytes()
    except OSError as exc:
        raise AuthoringStorageUnavailable(f"task {label} is unavailable") from exc
    if len(raw) != size:
        raise AuthoringValidationError(f"task {label} changed while it was read")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AuthoringValidationError(f"task {label} is not UTF-8") from exc


def _criteria_sources(root: Path) -> list[tuple[str, str]]:
    tests = root / "tests"
    if not tests.is_dir() or tests.is_symlink():
        return []
    candidates: list[Path] = []
    for candidate in tests.rglob("*"):
        candidates.append(candidate)
        if len(candidates) > MAX_TREE_ENTRIES:
            raise AuthoringValidationError("task tests contain too many entries")
    candidates.sort(key=lambda candidate: candidate.relative_to(tests).as_posix())
    if any(candidate.is_symlink() for candidate in candidates):
        raise AuthoringValidationError("task tests contain a symbolic link")
    dimensions = {
        candidate.name
        for candidate in candidates
        if candidate.parent == tests
        and candidate.is_dir()
        and not candidate.name.startswith((".", "__"))
    }
    sources: list[tuple[str, str]] = []
    total = 0
    for candidate in candidates:
        if not candidate.is_file():
            continue
        path = candidate.relative_to(root).as_posix()
        parts = PurePosixPath(path).parts
        is_python = path.endswith(".py") and (
            (not dimensions and len(parts) == 2)
            or (len(parts) == 3 and parts[1] in dimensions)
        )
        is_toml = path == "tests/reward.toml" or (
            len(parts) == 3 and parts[1] in dimensions and parts[2] == "rubric.toml"
        )
        if not (is_python or is_toml):
            continue
        source = _read_text(candidate, label=path)
        total += len(source.encode("utf-8"))
        if total > MAX_MANIFEST_BYTES:
            raise AuthoringValidationError("task criteria sources exceed 16 MiB")
        sources.append((path, source))
    return sources


@lru_cache(maxsize=8)
def _project_workspace(
    root: Path,
    archive_digest: str,
    expected_digest: str,
) -> tuple[str, CriteriaProjection]:
    # The archive identity is intentionally part of the bounded cache key.
    # Tasks are immutable, so a verified projection is safer to reuse than
    # repeatedly trusting mutable materialized cache files on every web read.
    del archive_digest
    if harbor_content_digest(root) != expected_digest:
        raise AuthoringValidationError(
            "stored task bundle does not match its Harbor digest"
        )
    return (
        _read_text(root / "instruction.md", label="instruction.md"),
        project_criteria_sources(_criteria_sources(root)),
    )


async def read_task_workspace(
    session: AsyncSession,
    storage: ObjectStorage,
    bundle_root: Path,
    principal: Principal,
    task_id: UUID,
) -> TaskWorkspace:
    task = await session.scalar(
        sa.select(Task).where(Task.task_id == task_id, visible_to(principal))
    )
    if task is None:
        raise AuthoringNotFound(f"no task {task_id}")
    if task.archive_digest is None:
        raise AuthoringValidationError("task bundle is absent from object storage")
    try:
        root = await materialise_bundle(storage, task.archive_digest, bundle_root)
    except OSError as exc:
        raise AuthoringStorageUnavailable("task bundle is unavailable") from exc
    try:
        instruction, criteria = await asyncio.to_thread(
            _project_workspace,
            root,
            task.archive_digest,
            task.digest,
        )
    except OSError as exc:
        raise AuthoringStorageUnavailable("task bundle is unavailable") from exc
    return TaskWorkspace(
        task=task,
        validity_gate=await session.get(ValidityGateResult, task.task_id),
        instruction=instruction,
        criteria=criteria,
        can_edit=(
            task.superseded_by_task_id is None
            and await may_edit(session, task, principal)
        ),
    )
