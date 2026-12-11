"""Project imported members and draft instructions into prompt listing rows."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.async_tasks import gather_without_cancelling
from ge_api.db.tables import (
    CustomBenchmarkTask,
    DraftRevision,
    PromptWorkspace,
    PromptWorkspaceDraft,
    RepoImportTask,
    Task,
    TaskDraft,
)
from ge_api.prompt_workspace_schemas import (
    PromptFileRead,
    PromptInstructionRecoveryRead,
    PromptTaskRead,
)
from ge_api.services.authoring import get_draft
from ge_api.services.prompt_discovery import (
    WorkspaceBase,
    WorkspaceInvalid,
    WorkspaceRefused,
)
from ge_api.services.task_tree import (
    MAX_CONCURRENT_MANIFEST_READS,
    ManifestReadBudget,
    read_visible_task_digests,
    read_visible_task_manifests,
)
from ge_cli_core.harbor.task_instruction import (
    MAX_TASK_TOML_BYTES,
    declared_instruction_paths,
)
from ge_core.bundle import bundle_entries, is_instruction_path
from ge_core.layer_manifest import LayerEntry
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage
from ge_core.task_tree import ManifestTree

#: The root instruction used when a task declares no steps.
INSTRUCTION_FILE = "instruction.md"


@dataclass(frozen=True, slots=True)
class InstructionLocation:
    """An imported instruction's folder, task identity and relative path."""

    folder: str
    task_id: UUID
    path: str
    retained_revision: UUID | None = None


def project_instruction_paths(folder: str, relative_paths: Iterable[str]) -> list[str]:
    """Expand declared or retained instruction paths without truncating selection."""
    return [f"{folder}/{relative}" for relative in relative_paths]


async def instruction_paths(
    storage: ObjectStorage,
    entries: tuple[LayerEntry, ...],
    *,
    budget: ManifestReadBudget | None = None,
) -> list[str]:
    """The executable instructions declared by this verified task manifest."""
    files = {}
    config = next((entry for entry in entries if entry.path == "task.toml"), None)
    if config is not None and not config.directory:
        files[config.path] = await (budget or ManifestReadBudget()).read_file(
            storage, config, max_bytes=MAX_TASK_TOML_BYTES
        )
    (paths,) = await gather_without_cancelling(
        [asyncio.to_thread(_declared_paths, entries, files)]
    )
    if isinstance(paths, BaseException):
        raise paths
    return paths


def _declared_paths(
    entries: tuple[LayerEntry, ...], files: dict[str, bytes]
) -> list[str]:
    """Index the verified tree and parse Harbor declarations in the same worker."""
    root = ManifestTree(entries, files).root
    return sorted(
        path.as_posix() for path in declared_instruction_paths(root) if path is not None
    )


async def workspace_drafts(
    session: AsyncSession,
    workspace: PromptWorkspace | None,
    *,
    limit: int | None = None,
) -> list[PromptWorkspaceDraft]:
    """The tasks whose instruction the workspace edited, by folder."""
    if workspace is None:
        return []
    rows = await session.scalars(
        sa.select(PromptWorkspaceDraft)
        .where(PromptWorkspaceDraft.workspace_id == workspace.workspace_id)
        .order_by(PromptWorkspaceDraft.path)
        .limit(limit)
    )
    return list(rows)


async def task_rows(
    session: AsyncSession, base: WorkspaceBase, *, limit: int | None = None
) -> Sequence[Row[tuple[str, UUID, str, str]]]:
    """The benchmark's members that the imported commit's folders became, by folder."""
    return (
        await session.execute(
            sa.select(RepoImportTask.path, Task.task_id, Task.org, Task.name)
            .join(Task, Task.task_id == RepoImportTask.task_id)
            .join(
                CustomBenchmarkTask,
                sa.and_(
                    CustomBenchmarkTask.task_id == Task.task_id,
                    CustomBenchmarkTask.benchmark_id == base.benchmark.benchmark_id,
                ),
            )
            .where(
                RepoImportTask.import_id == base.imported.import_id,
                RepoImportTask.state == "done",
            )
            .order_by(RepoImportTask.path)
            .limit(limit)
        )
    ).all()


async def inspect_task_draft(
    session: AsyncSession,
    storage: ObjectStorage,
    task_id: UUID,
    draft_id: UUID,
) -> tuple[UUID, list[str]]:
    """A draft's current revision and every changed file, including legacy roots."""
    return await task_draft_changes(session, storage, task_id, draft_id)


async def task_draft_changes(
    session: AsyncSession,
    storage: ObjectStorage,
    task_id: UUID,
    draft_id: UUID,
    *,
    budget: ManifestReadBudget | None = None,
) -> tuple[UUID, list[str]]:
    """A draft's current revision and every changed file in its task bundle."""
    draft = await session.get(TaskDraft, draft_id)
    task = await session.get(Task, task_id)
    assert draft is not None and task is not None and task.archive_digest is not None
    revision = await session.get(DraftRevision, draft.current_revision_id)
    assert revision is not None
    manifests = (
        await budget.read(storage, [task.archive_digest, revision.manifest_digest])
        if budget is not None
        else None
    )
    base_entries = (
        manifests[task.archive_digest]
        if manifests is not None
        else await bundle_entries(storage, task.archive_digest)
    )
    revised = (
        manifests[revision.manifest_digest]
        if manifests is not None
        else await bundle_entries(storage, revision.manifest_digest)
    )
    return revision.revision_id, _changed_files(base_entries, revised)


def _changed_files(
    base_entries: tuple[LayerEntry, ...], revised: tuple[LayerEntry, ...]
) -> list[str]:
    """Compare verified task entries without fetching either manifest again."""
    before = {entry.path: entry for entry in base_entries}
    after = {entry.path: entry for entry in revised}
    return sorted(
        path
        for path in before.keys() | after.keys()
        if before.get(path) != after.get(path)
        and not (before.get(path) or after[path]).directory
    )


@dataclass(frozen=True, slots=True)
class _TaskInput:
    """One imported member and the verified entries its row projects."""

    folder: str
    task_id: UUID
    name: str
    entries: tuple[LayerEntry, ...]


@dataclass(frozen=True, slots=True)
class _ListingProjection:
    """Verified inputs needed to project one bounded batch of task rows."""

    storage: ObjectStorage
    drafts: dict[str, PromptWorkspaceDraft]
    budget: ManifestReadBudget
    revisions: dict[UUID, tuple[UUID, str]]

    async def task_read(self, member: _TaskInput) -> PromptTaskRead:
        """Project one member without fetching its draft manifests again."""
        row = self.drafts.get(member.folder)
        revision_id = None
        other_changes = []
        changed = []
        paths = await instruction_paths(
            self.storage, member.entries, budget=self.budget
        )
        if row is not None:
            revision_id, digest = self.revisions[row.draft_id]
            changed = _changed_files(member.entries, self.budget.manifests[digest])
            other_changes = [
                path
                for path in changed
                if path != INSTRUCTION_FILE or path not in paths
            ]
        return PromptTaskRead(
            task_id=member.task_id,
            name=member.name,
            folder=member.folder,
            path=f"{member.folder}/{INSTRUCTION_FILE}",
            instruction_paths=project_instruction_paths(member.folder, paths),
            edited=row is not None,
            instruction_edited=any(path in paths for path in changed),
            draft_id=row.draft_id if row is not None else None,
            revision_id=revision_id,
            other_changes=other_changes,
        )


async def instruction_location(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    base: WorkspaceBase,
    path: str,
    *,
    budget: ManifestReadBudget | None = None,
) -> InstructionLocation | None:
    """The folder and task id when *path* is an imported task's instruction file."""
    folder, _, name = path.rpartition("/")
    if name != INSTRUCTION_FILE:
        return None
    for found, task_id, _, _ in await task_rows(session, base):
        relative = path.removeprefix(found + "/")
        if path.startswith(found + "/") and is_instruction_path(relative):
            budget = budget or ManifestReadBudget()
            manifests = await read_visible_task_manifests(
                session, storage, principal, [task_id], budget=budget
            )
            if relative not in await instruction_paths(
                storage, manifests[task_id], budget=budget
            ):
                retained = await session.scalar(
                    sa.select(PromptWorkspaceDraft)
                    .join(PromptWorkspace)
                    .where(
                        PromptWorkspace.benchmark_id == base.benchmark.benchmark_id,
                        PromptWorkspace.import_id == base.imported.import_id,
                        PromptWorkspaceDraft.path == found,
                        PromptWorkspaceDraft.task_id == task_id,
                    )
                    .with_for_update(of=PromptWorkspace)
                )
                if retained is not None:
                    revision, changed = await task_draft_changes(
                        session, storage, task_id, retained.draft_id, budget=budget
                    )
                    if relative in changed:
                        return InstructionLocation(
                            folder=found,
                            task_id=task_id,
                            path=relative,
                            retained_revision=revision,
                        )
                raise WorkspaceInvalid(
                    f"{path} is not an instruction this task declares"
                )
            return InstructionLocation(folder=found, task_id=task_id, path=relative)
    return None


async def retained_instruction_changes(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    row: PromptWorkspaceDraft,
    budget: ManifestReadBudget,
) -> tuple[list[str], UUID]:
    """Authorize and identify changed legacy instructions on the stored old task."""
    draft = await get_draft(session, principal, row.draft_id)
    if draft.base_task_id != row.task_id:
        raise WorkspaceRefused("Retained draft no longer matches its stored task")
    entries = (
        await read_visible_task_manifests(
            session, storage, principal, [row.task_id], budget=budget
        )
    )[row.task_id]
    declared = await instruction_paths(storage, entries, budget=budget)
    revision_id, changed = await task_draft_changes(
        session, storage, row.task_id, row.draft_id, budget=budget
    )
    assert revision_id is not None
    return sorted(
        path for path in changed if is_instruction_path(path) and path not in declared
    ), revision_id


async def retained_instruction_files(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    workspace: PromptWorkspace,
    budget: ManifestReadBudget,
) -> list[PromptInstructionRecoveryRead]:
    """Project explicit old identities without making them current runnable rows."""
    instructions = []
    for row in await workspace_drafts(session, workspace):
        instructions.extend(
            await _retained_instruction_row(session, storage, principal, row, budget)
        )
    return instructions


async def _retained_instruction_row(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    row: PromptWorkspaceDraft,
    budget: ManifestReadBudget,
) -> list[PromptInstructionRecoveryRead]:
    """Release an old task's base and revision entries after projecting recovery."""
    with budget.working_set():
        paths, revision_id = await retained_instruction_changes(
            session, storage, principal, row, budget
        )
        revision = await session.get_one(DraftRevision, revision_id)
        entries = {
            entry.path: entry for entry in budget.manifests[revision.manifest_digest]
        }
        return [
            PromptInstructionRecoveryRead(
                path=f"{row.path}/{relative}",
                size=(entries[relative].size or 0) if relative in entries else 0,
                digest=entries[relative].digest if relative in entries else None,
                edited=True,
                instruction_recovery=True,
                folder=row.path,
                task_id=row.task_id,
                draft_id=row.draft_id,
                revision_id=revision_id,
            )
            for relative in paths
        ]


async def listed_task_rows(
    session: AsyncSession, base: WorkspaceBase
) -> Sequence[Row[tuple[str, UUID, str, str]]]:
    """The complete member set before any listing-driven draft migration."""
    return await task_rows(session, base)


async def _draft_revisions(
    session: AsyncSession, draft_ids: list[UUID]
) -> dict[UUID, tuple[UUID, str]]:
    """Fetch current revision metadata without retaining full task inputs."""
    return {
        draft_id: (revision_id, digest)
        for draft_id, revision_id, digest in (
            await session.execute(
                sa.select(
                    TaskDraft.draft_id,
                    DraftRevision.revision_id,
                    DraftRevision.manifest_digest,
                )
                .join(
                    DraftRevision,
                    DraftRevision.revision_id == TaskDraft.current_revision_id,
                )
                .where(
                    TaskDraft.draft_id
                    == sa.any_(sa.literal(draft_ids, sa.ARRAY(sa.Uuid)))
                )
            )
            if draft_ids
            else []
        )
    }


async def list_prompt_tasks(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    members: Sequence[Row[tuple[str, UUID, str, str]]],
    drafts: dict[str, PromptWorkspaceDraft],
    *,
    budget: ManifestReadBudget | None = None,
) -> tuple[list[PromptTaskRead], list[PromptFileRead]]:
    """Project each member the caller may read, since an organization's benchmark can
    hold others, releasing full inputs between bounded batches."""
    budget = budget or ManifestReadBudget()
    digests = await read_visible_task_digests(
        session, principal, [row[1] for row in members], skip_hidden=True
    )
    members = [row for row in members if row[1] in digests]
    draft_ids = [drafts[row[0]].draft_id for row in members if row[0] in drafts]
    revisions = await _draft_revisions(session, draft_ids)
    assert len(revisions) == len(set(draft_ids))
    tasks, unlisted = [], []
    for start in range(0, len(members), MAX_CONCURRENT_MANIFEST_READS):
        batch = members[start : start + MAX_CONCURRENT_MANIFEST_READS]
        projected, retained = await _project_task_batch(
            storage, batch, drafts, revisions, digests, budget
        )
        tasks.extend(projected)
        unlisted.extend(retained)
    return tasks, unlisted


async def _project_task_batch(
    storage: ObjectStorage,
    members: Sequence[Row[tuple[str, UUID, str, str]]],
    drafts: dict[str, PromptWorkspaceDraft],
    revisions: dict[UUID, tuple[UUID, str]],
    digests: dict[UUID, str],
    budget: ManifestReadBudget,
) -> tuple[list[PromptTaskRead], list[PromptFileRead]]:
    """Read and project one batch without retaining its full inputs in later batches."""
    with budget.working_set():
        manifests = await budget.read(storage, [digests[row[1]] for row in members])
        await budget.read(
            storage,
            [
                revisions[drafts[row[0]].draft_id][1]
                for row in members
                if row[0] in drafts
            ],
        )
        await budget.read_files(
            storage,
            [
                entry
                for entries in manifests.values()
                for entry in entries
                if entry.path == "task.toml" and not entry.directory
            ],
            max_bytes=MAX_TASK_TOML_BYTES,
        )
        projection = _ListingProjection(storage, drafts, budget, revisions)
        tasks = [
            await projection.task_read(
                _TaskInput(
                    folder, task_id, f"{org}/{name}", manifests[digests[task_id]]
                )
            )
            for folder, task_id, org, name in members
        ]
        unlisted = []
        for task in tasks:
            if task.draft_id is None:
                continue
            _, digest = revisions[task.draft_id]
            files = {entry.path: entry for entry in budget.manifests[digest]}
            prefix = task.folder + "/"
            declared = {path.removeprefix(prefix) for path in task.instruction_paths}
            for relative in task.other_changes:
                if not is_instruction_path(relative) or relative in declared:
                    continue
                entry = files.get(relative)
                unlisted.append(
                    PromptFileRead(
                        path=prefix + relative,
                        size=(entry.size or 0) if entry else 0,
                        edited=True,
                        instruction_recovery=True,
                        digest=entry.digest if entry else None,
                    )
                )
        return tasks, unlisted
