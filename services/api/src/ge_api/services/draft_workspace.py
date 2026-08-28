"""One coherent, visibility-filtered projection of an immutable draft revision."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import PurePosixPath
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import DraftRevision, Task
from ge_api.services.authoring import (
    MAX_FILE_BYTES,
    MAX_MANIFEST_BYTES,
    AuthoringDraft,
    AuthoringStorageUnavailable,
    AuthoringTreeEntry,
    AuthoringValidationError,
    DraftRevisionGate,
    get_draft,
    list_draft_revision_tree,
    read_draft_revision_gate,
    read_draft_revision_texts,
)
from ge_api.services.authoring_criteria import (
    CriteriaProjection,
    project_criteria_sources,
)
from ge_api.services.bundles import BundleError, task_toml_app_slugs
from ge_api.services.visibility import visible_to
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage

MAX_CRITERION_FILES = 512
MAX_CRITERIA_BYTES = MAX_MANIFEST_BYTES


@dataclass(frozen=True, slots=True)
class DraftWorkspace:
    draft: AuthoringDraft
    parent_task_id: UUID | None
    instruction: str
    task_toml: str
    app_slugs: tuple[str, ...]
    criteria: CriteriaProjection
    gate: DraftRevisionGate
    tree: tuple[AuthoringTreeEntry, ...]


def _criterion_paths(entries: tuple[AuthoringTreeEntry, ...]) -> list[str]:
    directories = {entry.path for entry in entries if entry.directory}
    dimensions = {
        parts[1]
        for path in directories
        if len(parts := PurePosixPath(path).parts) == 2
        and parts[0] == "tests"
        and not parts[1].startswith((".", "__"))
    }
    selected: list[str] = []
    total = 0
    for entry in entries:
        path = entry.path
        if entry.directory or not path.startswith("tests/"):
            continue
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
        if entry.size_bytes is None:
            raise AuthoringValidationError(f"draft file {path} has no size")
        if entry.size_bytes > MAX_FILE_BYTES:
            raise AuthoringValidationError(f"draft file {path} exceeds 2 MiB")
        if len(selected) >= MAX_CRITERION_FILES:
            raise AuthoringValidationError("task has too many criterion files")
        total += entry.size_bytes or 0
        if total > MAX_CRITERIA_BYTES:
            raise AuthoringValidationError("task criteria sources exceed 16 MiB")
        selected.append(path)
    return selected


def _project(
    task_toml: str, sources: list[tuple[str, str]]
) -> tuple[tuple[str, ...], CriteriaProjection]:
    try:
        apps = task_toml_app_slugs(task_toml)
    except BundleError as exc:
        raise AuthoringValidationError("draft task.toml is invalid") from exc
    return apps, project_criteria_sources(sources)


async def read_draft_workspace(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    draft_id: UUID,
) -> DraftWorkspace:
    draft = await get_draft(session, principal, draft_id)
    revision = await session.get(DraftRevision, draft.current_revision_id)
    if revision is None or revision.draft_id != draft.draft_id:
        raise RuntimeError(f"draft {draft.draft_id} has no valid current revision")

    try:
        entries = await list_draft_revision_tree(storage, revision)
        criterion_paths = await asyncio.to_thread(_criterion_paths, entries)
        texts = await read_draft_revision_texts(
            storage,
            entries,
            ["instruction.md", "task.toml", *criterion_paths],
        )
    except OSError as exc:
        raise AuthoringStorageUnavailable(
            "draft workspace storage is unavailable"
        ) from exc
    sources = [(path, texts[path]) for path in criterion_paths]
    apps, criteria = await asyncio.to_thread(_project, texts["task.toml"], sources)

    parent_task_id = None
    if draft.forked_from_digest is not None:
        parent_task_id = await session.scalar(
            sa.select(Task.task_id).where(
                Task.digest == draft.forked_from_digest,
                visible_to(principal),
            )
        )

    return DraftWorkspace(
        draft=draft,
        parent_task_id=parent_task_id,
        instruction=texts["instruction.md"],
        task_toml=texts["task.toml"],
        app_slugs=apps,
        criteria=criteria,
        gate=await read_draft_revision_gate(
            session, principal, draft.draft_id, revision.revision_id
        ),
        tree=entries,
    )
