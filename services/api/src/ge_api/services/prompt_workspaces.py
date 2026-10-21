"""A repository benchmark's prompt workspace: the prompts its repository declares at
the imported commit, and the edits the owner keeps on the platform before committing."""

from __future__ import annotations

import hashlib
import tarfile
import zlib
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import aclosing, contextmanager, suppress
from dataclasses import dataclass
from fnmatch import fnmatchcase
from functools import partial, wraps
from typing import Concatenate
from uuid import UUID

import httpx
import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api import prompt_listing_limits as listing_limits
from ge_api.db.tables import (
    DraftRevision,
    PromptWorkspace,
    PromptWorkspaceDraft,
    PromptWorkspaceFile,
    PromptWorkspaceView,
    SkillOverlay,
    Task,
)
from ge_api.prompt_workspace_schemas import (
    InstructionOutcome,
    InstructionsEdit,
    InstructionsEditRead,
    PromptEditRead,
    PromptFileRead,
    PromptListingRead,
    PromptOverlaysRead,
    PromptPicks,
    PromptPullRequestLink,
    PromptPullRequestRead,
    PromptRebaseConflictRead,
    PromptRecoveryPrecondition,
    PromptSkillRead,
    PromptTreeEntry,
    PromptTreeRead,
    PromptViewRead,
    PromptViewWrite,
)
from ge_api.services.authoring import (
    MAX_FILE_BYTES,
    AuthoringError,
    AuthoringNotFound,
    AuthoringValidationError,
    create_or_resume_draft,
    delete_draft_file,
    get_draft,
    read_bundle_text,
    read_draft_file,
    read_draft_revision_file,
    write_draft_file,
)
from ge_api.services.bundle_stream import UploadRefused
from ge_api.services.prompt_discovery import (
    RepoRead,
    RepoReadInput,
    WorkspaceBase,
    WorkspaceInvalid,
    WorkspaceNotFound,
    WorkspaceRefused,
    fetch_repo_read,
    load_base,
    lock_source,
    lock_source_import,
    prepare_repo_read,
    prompts_from_picks,
    read_repo,
    revalidate_repo_read,
)
from ge_api.services.prompt_task_listing import (
    INSTRUCTION_FILE,
    InstructionPathBudget,
    instruction_location,
    instruction_paths,
    list_prompt_tasks,
    listed_task_rows,
    retained_instruction_changes,
    retained_instruction_files,
    task_draft_changes,
    task_rows,
    workspace_drafts,
)
from ge_api.services.prompt_task_listing import inspect_task_draft as inspect_task_draft
from ge_api.services.repo_imports import name_import
from ge_api.services.skill_overlays import store_skill_overlay
from ge_api.services.task_tree import (
    ManifestReadBudget,
    TaskTreeUnavailable,
    _drain_reads,
    read_visible_task_manifests,
)
from ge_core.bundle import SKILL_FILE, bundle_entries, is_instruction_path
from ge_core.github_app import (
    GithubApp,
    GithubBranchExists,
    GithubNotFastForward,
    GithubWriteRefused,
    TreeEntry,
)
from ge_core.layer_manifest import LayerEntry
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage
from ge_core.repo_manifest import Prompts
from ge_core.repo_tasks import REGULAR_MODES
from ge_core.storage_stream import TooLarge, stored_chunks

__all__ = [
    "is_instruction_path",
    "RepoRead",
    "RepoReadInput",
    "WorkspaceBase",
    "fetch_repo_read",
    "load_base",
    "lock_source",
    "lock_source_import",
    "prepare_repo_read",
    "ArchiveMember",
    "WorkspaceInvalid",
    "WorkspaceNotFound",
    "WorkspaceRefused",
    "build_overlays",
    "discard_prompt_file",
    "edit_instructions",
    "list_prompts",
    "read_prompt_file",
    "save_prompt_file",
    "save_prompt_files",
    "skill_source_paths",
]


@dataclass(frozen=True, slots=True)
class RepoPrompts:
    """The repository at the base commit, read once under the owner's access."""

    token: str
    tree: list[TreeEntry]
    prompts: Prompts
    #: The prompts are the owner's picks rather than the manifest's `[prompts]`.
    picked: bool = False

    def files(self) -> dict[str, TreeEntry]:
        """Every skill and template file the repository declares, by path."""
        found = {e.path: e for e in template_files(self.tree, self.prompts)}
        for files in skill_files(self.tree, self.prompts.skills).values():
            found.update({e.path: e for e in files})
        return found


@contextmanager
def _authoring_refusals() -> Iterator[None]:
    """Read a draft error as the workspace's own: invalid input, or a refusal."""
    try:
        yield
    except AuthoringValidationError as exc:
        raise WorkspaceInvalid(str(exc)) from exc
    except AuthoringError as exc:
        raise WorkspaceRefused(str(exc)) from exc


async def open_repo(
    session: AsyncSession,
    base: WorkspaceBase,
    github: GithubApp,
    *,
    prepared: RepoRead | None = None,
) -> RepoPrompts:
    """Bind authorized remote data to revalidated rows in the caller transaction."""
    read = prepared or await read_repo(base, github)
    revalidate_repo_read(base, read)
    if (base.source.full_name, base.source.default_branch) != (
        read.full_name,
        read.default_branch,
    ):
        base.source.full_name, base.source.default_branch = (
            read.full_name,
            read.default_branch,
        )
        await session.flush()
    path = base.imported.manifest_path
    if path is None:
        await name_import(session, base.imported, read.reports)
        path = base.imported.manifest_path
    named = [report for report in read.reports if report.path == path]
    if not named:
        raise WorkspaceRefused(
            "this import's eval set cannot be told from its folders; import again"
        )
    report = named[0]
    if report.status == "invalid":
        raise WorkspaceRefused(
            f"ge.toml at {base.imported.commit_sha[:7]}: {report.reason}"
        )
    if report.tree is None:
        raise WorkspaceRefused("The imported repository commit is unavailable")
    picks = await session.scalar(
        sa.select(PromptWorkspace)
        .where(
            PromptWorkspace.benchmark_id == base.benchmark.benchmark_id,
            PromptWorkspace.picked_skills.is_not(None),
        )
        .execution_options(populate_existing=True)
    )
    prompts = report.manifest.prompts if report.manifest else Prompts()
    if picks is not None:
        chosen = prompts_from_picks(picks.picked_skills or [], picks.picked_files or [])
        chosen = chosen.model_copy(update={"mirrors": prompts.mirrors})
        return RepoPrompts(read.token, report.tree, chosen, picked=True)
    return RepoPrompts(read.token, report.tree, prompts)


def _regular(tree: list[TreeEntry]) -> list[TreeEntry]:
    """The tree's plain files; links and submodules are not prompts."""
    return [e for e in tree if e.kind == "blob" and e.mode in REGULAR_MODES]


def _path(entry: TreeEntry) -> str:
    """The sort key of a tree entry."""
    return entry.path


def skill_files(tree: list[TreeEntry], roots: list[str]) -> dict[str, list[TreeEntry]]:
    """Each skill folder's files, by folder path: a root holding `SKILL.md` is one
    skill, and any other root's child folders that hold one are skills."""
    found: dict[str, list[TreeEntry]] = {}
    paths = {entry.path for entry in tree}
    for root in roots:
        if f"{root}/{SKILL_FILE}" in paths:
            found[root] = [e for e in _regular(tree) if e.path.startswith(root + "/")]
            continue
        for entry in _regular(tree):
            if not entry.path.startswith(root + "/"):
                continue
            name, slash, _ = entry.path[len(root) + 1 :].partition("/")
            if slash:
                found.setdefault(f"{root}/{name}", []).append(entry)
    return {
        folder: sorted(found[folder], key=_path)
        for folder in sorted(found)
        if f"{folder}/{SKILL_FILE}" in paths
    }


def _glob_matches(pattern: str, path: str) -> bool:
    """Whether *path* matches *pattern* folder by folder: `**` spans any number of
    folders and other parts use `fnmatchcase`, so no pattern backtracks unboundedly."""
    wanted = pattern.split("/")

    def spread(positions: set[int]) -> set[int]:
        """*positions* plus each one past a `**`, which may span no folder."""
        grown = set(positions)
        for index in range(len(wanted)):
            if index in grown and wanted[index] == "**":
                grown.add(index + 1)
        return grown

    positions = spread({0})
    for part in path.split("/"):
        positions = spread(
            {
                index if wanted[index] == "**" else index + 1
                for index in positions
                if index < len(wanted)
                and (wanted[index] == "**" or fnmatchcase(part, wanted[index]))
            }
        )
    return len(wanted) in positions


def template_files(tree: list[TreeEntry], prompts: Prompts) -> list[TreeEntry]:
    """Files matching `[prompts].files` that no declared skill folder already holds."""
    inside = {
        e.path for files in skill_files(tree, prompts.skills).values() for e in files
    }
    return sorted(
        (
            e
            for e in _regular(tree)
            if e.path not in inside
            and any(_glob_matches(pattern, e.path) for pattern in prompts.files)
        ),
        key=_path,
    )


async def _workspace(
    session: AsyncSession, base: WorkspaceBase, *, create: bool
) -> PromptWorkspace | None:
    """The benchmark's workspace, locked; made first when *create* and it has none."""
    query = (
        sa.select(PromptWorkspace)
        .where(PromptWorkspace.benchmark_id == base.benchmark.benchmark_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    workspace = await session.scalar(query)
    if workspace is None and create:
        await session.execute(
            pg_insert(PromptWorkspace)
            .values(
                benchmark_id=base.benchmark.benchmark_id,
                import_id=base.imported.import_id,
            )
            .on_conflict_do_nothing(index_elements=["benchmark_id"])
        )
        workspace = await session.scalar(query)
    return workspace


async def synchronize_workspace(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    base: WorkspaceBase,
    *,
    create: bool = False,
    members: Mapping[str, UUID] | None = None,
    budget: ManifestReadBudget | None = None,
) -> PromptWorkspace | None:
    """The workspace with its task drafts moved onto the benchmark's current import."""
    workspace = await _workspace(session, base, create=create)
    if workspace is not None and workspace.import_id != base.imported.import_id:
        if members is None:
            members = {
                folder: task_id
                for folder, task_id, _, _ in await task_rows(session, base)
            }
        drafts = await workspace_drafts(
            session,
            workspace,
            limit=listing_limits.MAX_TASK_MANIFESTS + 1 if budget is not None else None,
        )
        if budget is not None and len(drafts) > listing_limits.MAX_TASK_MANIFESTS:
            raise TaskTreeUnavailable(
                "Prompt draft migration exceeds synchronous capacity "
                f"({listing_limits.MAX_TASK_MANIFESTS} drafts); use a smaller workspace"
            )
        for row in drafts:
            await _rebase_draft(
                session,
                storage,
                principal,
                workspace,
                row,
                members.get(row.path),
                budget=budget,
            )
        workspace.import_id = base.imported.import_id
        await session.flush()
    return workspace


class _LegacyInstructionConflict(WorkspaceRefused):
    """A preserved legacy instruction needs review before import migration."""


async def _rebase_draft(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    workspace: PromptWorkspace,
    row: PromptWorkspaceDraft,
    task_id: UUID | None,
    *,
    budget: ManifestReadBudget | None = None,
) -> None:
    """Rebase declared edits, refusing legacy instructions before replacing their
    draft link; a removed folder drops its declared edits."""
    if task_id == row.task_id:
        return
    with _authoring_refusals():
        old_task = await session.get_one(Task, row.task_id)
        assert old_task.archive_digest is not None
        changes = {}
        if budget is None:
            entries = await bundle_entries(storage, old_task.archive_digest)
            comparison_budget = ManifestReadBudget(
                manifests={old_task.archive_digest: entries}
            )
        else:
            entries = (await budget.read(storage, [old_task.archive_digest]))[
                old_task.archive_digest
            ]
            comparison_budget = budget
        declared = await instruction_paths(storage, entries, budget=comparison_budget)
        _, edited = await task_draft_changes(
            session, storage, row.task_id, row.draft_id, budget=comparison_budget
        )
        legacy = sorted(
            path
            for path in edited
            if is_instruction_path(path) and path not in declared
        )
        if legacy:
            raise _LegacyInstructionConflict(
                "Saved legacy instruction edits need review before rebasing: "
                + ", ".join(f"{row.path}/{path}" for path in legacy)
                + f". Draft {row.draft_id} was preserved."
            )
        for path in declared:
            text = await instruction_text(
                session, storage, principal, workspace, row.path, row.task_id, path
            )
            if text != await _base_text(storage, old_task, path):
                changes[path] = text
        folder = row.path
        await session.delete(row)
        await session.flush()
        if task_id is not None:
            new_task = await session.get_one(Task, task_id)
            assert new_task.archive_digest is not None
            new_entries = (
                (await budget.read(storage, [new_task.archive_digest]))[
                    new_task.archive_digest
                ]
                if budget is not None
                else await bundle_entries(storage, new_task.archive_digest)
            )
            present = await instruction_paths(storage, new_entries, budget=budget)
            for path, text in changes.items():
                if path not in present:
                    continue
                await _set_instruction(
                    session, storage, principal, workspace, folder, task_id, path, text
                )


async def _edited_files(
    session: AsyncSession, workspace: PromptWorkspace | None
) -> dict[str, PromptWorkspaceFile]:
    """The workspace's edited skill and template files, by path."""
    if workspace is None:
        return {}
    rows = await session.scalars(
        sa.select(PromptWorkspaceFile).where(
            PromptWorkspaceFile.workspace_id == workspace.workspace_id
        )
    )
    return {row.path: row for row in rows}


def _file_read(
    entry: TreeEntry, edits: dict[str, PromptWorkspaceFile]
) -> PromptFileRead:
    """A tree file as listed, marked when the workspace edited it."""
    edit = edits.get(entry.path)
    return PromptFileRead(
        path=entry.path,
        size=edit.size_bytes if edit else entry.size,
        edited=edit is not None,
        changed_upstream=edit is not None and edit.base_blob_sha != entry.sha,
        digest=edit.digest if edit else None,
    )


def _unlisted_read(
    path: str, edit: PromptWorkspaceFile, entry: TreeEntry | None
) -> PromptFileRead:
    """An edit the listing no longer shows, changed upstream when its file left."""
    return PromptFileRead(
        path=path,
        size=edit.size_bytes,
        edited=True,
        changed_upstream=entry is None or entry.sha != edit.base_blob_sha,
        digest=edit.digest,
    )


async def list_prompts(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    benchmark_id: UUID,
    github: GithubApp,
) -> PromptListingRead:
    """List repository prompts under one complete discovery admission."""
    with listing_limits.listing_slot(principal.user_id):
        return await _list_prompts(session, storage, principal, benchmark_id, github)


async def list_prepared_prompts(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    benchmark_id: UUID,
    github: GithubApp,
    *,
    prepared: RepoRead,
) -> PromptListingRead:
    """Project detached reads while the router retains its discovery admission."""
    return await _list_prompts(
        session, storage, principal, benchmark_id, github, prepared=prepared
    )


async def _list_prompts(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    benchmark_id: UUID,
    github: GithubApp,
    *,
    prepared: RepoRead | None = None,
) -> PromptListingRead:
    """Collect a complete prompt selection under the caller's listing admission."""
    if prepared is None:
        prepared = await read_repo(
            await load_base(session, principal, benchmark_id), github
        )
    await lock_source(session, benchmark_id)
    base = await load_base(
        session, principal, benchmark_id, refresh=prepared is not None
    )
    repo = await open_repo(session, base, github, prepared=prepared)
    members = await listed_task_rows(session, base)
    budget = ManifestReadBudget(remaining=listing_limits.MAX_MANIFEST_READ_BYTES)
    output = InstructionPathBudget(listing_limits.MAX_INSTRUCTION_PATH_JSON_BYTES)
    workspace, conflict = await _listing_workspace(
        session,
        storage,
        principal,
        base,
        {folder: task_id for folder, task_id, _, _ in members},
        budget,
        output,
    )
    edits = await _edited_files(session, workspace)
    current_members = {folder: task_id for folder, task_id, _, _ in members}
    drafts = {
        row.path: row
        for row in await workspace_drafts(session, workspace)
        if row.task_id == current_members.get(row.path)
    }
    skills = [
        PromptSkillRead(
            folder=folder.rpartition("/")[2],
            path=folder,
            files=[_file_read(entry, edits) for entry in files],
        )
        for folder, files in skill_files(repo.tree, repo.prompts.skills).items()
    ]
    templates = [_file_read(e, edits) for e in template_files(repo.tree, repo.prompts)]
    listed = {f.path for s in skills for f in s.files} | {f.path for f in templates}
    tree = {entry.path: entry for entry in repo.tree}
    tasks, legacy = await list_prompt_tasks(
        session, storage, principal, members, drafts, budget=budget, output=output
    )
    listing = PromptListingRead(
        picked=repo.picked,
        pull_request=_pull_link(workspace),
        benchmark_id=benchmark_id,
        source_id=base.source.source_id,
        full_name=base.source.full_name,
        commit=base.imported.commit_sha,
        skills=skills,
        files=templates,
        roots=PromptPicks(
            skills=list(repo.prompts.skills), files=list(repo.prompts.files)
        ),
        unlisted=[
            _unlisted_read(path, edit, tree.get(path))
            for path, edit in sorted(edits.items())
            if path not in listed
        ]
        + legacy,
        tasks=tasks,
        view=await read_view(session, principal, benchmark_id),
        rebase_conflict=conflict,
    )

    return listing


async def _listing_workspace(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    base: WorkspaceBase,
    members: Mapping[str, UUID],
    budget: ManifestReadBudget,
    output: InstructionPathBudget,
) -> tuple[PromptWorkspace | None, PromptRebaseConflictRead | None]:
    """Rollback only a legacy rebase conflict and return explicit old identities."""
    workspace = await _workspace(session, base, create=False)
    if workspace is None or workspace.import_id == base.imported.import_id:
        return workspace, None
    try:
        async with session.begin_nested():
            await synchronize_workspace(
                session, storage, principal, base, members=members, budget=budget
            )
    except _LegacyInstructionConflict as exc:
        workspace = await _workspace(session, base, create=False)
        assert workspace is not None
        with _authoring_refusals():
            instructions = await retained_instruction_files(
                session, storage, principal, workspace, budget, output
            )
        assert instructions
        return workspace, PromptRebaseConflictRead(
            message=str(exc), import_id=workspace.import_id, instructions=instructions
        )
    return workspace, None


@dataclass(frozen=True, slots=True)
class _RetainedInstruction:
    """A locked workspace location bound to one immutable old draft revision."""

    workspace: PromptWorkspace
    location: tuple[str, UUID, str]
    draft_id: UUID
    revision_id: UUID


def _require_recovery_identity(
    retained: _RetainedInstruction | None,
    expected: PromptRecoveryPrecondition | None,
) -> None:
    """Refuse stale recovery intent before any current-file fallback."""
    if retained is not None and expected is None:
        raise WorkspaceRefused(
            "Retained instruction recovery requires its draft and revision; reload"
        )
    if expected is not None and (
        retained is None
        or retained.draft_id != expected.draft_id
        or retained.revision_id != expected.revision_id
    ):
        raise WorkspaceRefused("Retained instruction changed; reload before continuing")


async def _retained_instruction(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    base: WorkspaceBase,
    path: str,
) -> _RetainedInstruction | None:
    """Match only an exact changed legacy path on a locked stale workspace."""
    folder, _, name = path.rpartition("/")
    if name != INSTRUCTION_FILE:
        return None
    workspace = await _workspace(session, base, create=False)
    if workspace is None or workspace.import_id == base.imported.import_id:
        return None
    folders = [folder]
    parts = path.rsplit("/", 3)
    if len(parts) == 4 and parts[1] == "steps":
        folders.append(parts[0])
    rows = await session.scalars(
        sa.select(PromptWorkspaceDraft).where(
            PromptWorkspaceDraft.workspace_id == workspace.workspace_id,
            PromptWorkspaceDraft.path.in_(folders),
        )
    )
    for row in rows:
        relative = path.removeprefix(row.path + "/")
        if not is_instruction_path(relative):
            continue
        with _authoring_refusals():
            paths, revision = await retained_instruction_changes(
                session, storage, principal, row, ManifestReadBudget()
            )
        if relative in paths:
            return _RetainedInstruction(
                workspace, (row.path, row.task_id, relative), row.draft_id, revision
            )
    return None


async def read_view(
    session: AsyncSession, principal: Principal, benchmark_id: UUID
) -> PromptViewRead:
    """The caller's remembered ticks here; empty and unsaved without a row."""
    row = await session.get(PromptWorkspaceView, (principal.user_id, benchmark_id))
    if row is None:
        return PromptViewRead()
    return PromptViewRead(
        open_paths=list(row.open_paths),
        selected_task_ids=list(row.selected_task_ids),
        saved=True,
    )


async def save_view(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    view: PromptViewWrite,
) -> PromptViewRead:
    """Replace the caller's ticks on a benchmark they can read; never shared."""
    await load_base(session, principal, benchmark_id)
    values = {
        "user_id": principal.user_id,
        "benchmark_id": benchmark_id,
        "open_paths": view.open_paths,
        "selected_task_ids": view.selected_task_ids,
    }
    await session.execute(
        pg_insert(PromptWorkspaceView)
        .values(values)
        .on_conflict_do_update(
            index_elements=["user_id", "benchmark_id"],
            set_={
                "open_paths": view.open_paths,
                "selected_task_ids": view.selected_task_ids,
                "updated_at": sa.func.now(),
            },
        )
    )
    return PromptViewRead(**view.model_dump(), saved=True)


async def _base_text(
    storage: ObjectStorage, task: Task, path: str = INSTRUCTION_FILE
) -> str:
    """A task version's committed instruction."""
    text = await _committed_instruction_text(storage, task, path)
    if text is None:
        raise WorkspaceRefused(f"draft has no file {path}")
    return text


async def _committed_instruction_text(
    storage: ObjectStorage, task: Task, path: str
) -> str | None:
    """Distinguish a missing committed instruction from an empty one."""
    if task.archive_digest is None:
        raise WorkspaceRefused(f"task {task.task_id} has no stored bundle")
    with _authoring_refusals():
        try:
            return await read_bundle_text(storage, task.archive_digest, path)
        except AuthoringNotFound:
            return None


async def instruction_text(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    workspace: PromptWorkspace | None,
    folder: str,
    task_id: UUID,
    path: str = INSTRUCTION_FILE,
) -> str:
    """The task's instruction as the workspace has it: the draft's, else committed."""
    row = None
    if workspace is not None:
        row = await session.get(PromptWorkspaceDraft, (workspace.workspace_id, folder))
    if row is not None:
        with _authoring_refusals():
            file = await read_draft_file(
                session, storage, principal, row.draft_id, path
            )
        return file.content
    return await _base_text(storage, await session.get_one(Task, task_id), path)


async def _set_instruction(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    workspace: PromptWorkspace,
    folder: str,
    task_id: UUID,
    path: str,
    text: str | None,
    *,
    retained_revision: UUID | None = None,
) -> PromptWorkspaceDraft | None:
    """Set draft text, or remove a retained addition when *text* is None."""
    base_text = await _committed_instruction_text(
        storage, await session.get_one(Task, task_id), path
    )
    row = await session.get(PromptWorkspaceDraft, (workspace.workspace_id, folder))
    if row is None and text == base_text:
        return None
    if retained_revision is None:
        draft = await create_or_resume_draft(session, storage, principal, task_id)
    else:
        assert row is not None and row.task_id == task_id
        draft = await get_draft(session, principal, row.draft_id, for_update=True)
        if draft.current_revision_id != retained_revision:
            raise WorkspaceRefused("Retained draft changed; reload before saving")
    try:
        current = await read_draft_file(
            session, storage, principal, draft.draft_id, path
        )
        current_text, current_revision = current.content, current.revision_id
    except AuthoringNotFound:
        if retained_revision is None:
            raise
        current_text, current_revision = None, retained_revision
    if text is None:
        await delete_draft_file(
            session,
            storage,
            principal,
            draft.draft_id,
            path,
            expected_revision=current_revision,
            allow_missing_base_root=(
                path == INSTRUCTION_FILE
                and base_text is None
                and row is not None
                and row.task_id == task_id
            ),
        )
    elif current_text != text:
        await write_draft_file(
            session,
            storage,
            principal,
            draft.draft_id,
            path,
            text,
            expected_revision=current_revision,
        )
    _, changes = await task_draft_changes(session, storage, task_id, draft.draft_id)
    if not changes:
        if row is not None:
            await session.delete(row)
            await session.flush()
        return None
    if row is None:
        row = PromptWorkspaceDraft(
            workspace_id=workspace.workspace_id,
            path=folder,
            task_id=task_id,
            draft_id=draft.draft_id,
        )
        session.add(row)
    else:
        row.task_id, row.draft_id = task_id, draft.draft_id
    await session.flush()
    return row


def _blob_sha(data: bytes) -> str:
    """Git's object id for a blob holding *data*."""
    header = b"blob %d\0" % len(data)
    return hashlib.sha1(header + data, usedforsecurity=False).hexdigest()


def _check_file_size(data: bytes) -> None:
    """Refuse oversized prompt bytes before any storage or database write."""
    if len(data) > MAX_FILE_BYTES:
        raise WorkspaceInvalid(f"a prompt file is at most {MAX_FILE_BYTES} bytes")


def _admitted_prompt_file[T, **P](
    operation: Callable[
        Concatenate[AsyncSession, ObjectStorage, Principal, P], Awaitable[T]
    ],
) -> Callable[Concatenate[AsyncSession, ObjectStorage, Principal, P], Awaitable[T]]:
    """Bound file preparation and drain owned work before releasing admission."""

    @wraps(operation)
    async def admitted(
        session: AsyncSession,
        storage: ObjectStorage,
        principal: Principal,
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> T:
        """Propagate cancellation after preparation drains; callers own commits."""
        with listing_limits.listing_slot(principal.user_id):
            (result,) = await _drain_reads(
                [operation(session, storage, principal, *args, **kwargs)]
            )
            if isinstance(result, BaseException):
                raise result
            return result

    return admitted


@_admitted_prompt_file
async def save_prompt_file(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    github: GithubApp,
    benchmark_id: UUID,
    path: str,
    data: bytes,
    *,
    recovery: PromptRecoveryPrecondition | None = None,
) -> PromptEditRead:
    """Save declared prompt bytes through task drafts or the shared workspace."""
    _check_file_size(data)
    base = await load_base(session, principal, benchmark_id, writable=True)
    retained = await _retained_instruction(session, storage, principal, base, path)
    _require_recovery_identity(retained, recovery)
    task = (
        retained.location
        if retained
        else await instruction_location(session, storage, principal, base, path)
    )
    if task is not None:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise WorkspaceInvalid(f"{path} is not UTF-8 text") from exc
        workspace = (
            retained.workspace
            if retained
            else await synchronize_workspace(
                session, storage, principal, base, create=True
            )
        )
        assert workspace is not None
        with _authoring_refusals():
            row = await _set_instruction(
                session,
                storage,
                principal,
                workspace,
                *task,
                text,
                retained_revision=retained.revision_id if retained else None,
            )
        saved_draft_id = (
            row.draft_id if row else retained.draft_id if retained else None
        )
        return PromptEditRead(
            path=path,
            edited=row is not None,
            size=len(data),
            draft_id=saved_draft_id,
            revision_id=(
                await get_draft(session, principal, saved_draft_id)
            ).current_revision_id
            if saved_draft_id
            else None,
        )
    repo = await open_repo(session, base, github)
    entry = repo.files().get(path)
    if entry is None:
        raise WorkspaceInvalid(f"{path} is not a prompt file this repository declares")
    unchanged = _blob_sha(data) == entry.sha
    workspace = await synchronize_workspace(
        session, storage, principal, base, create=not unchanged
    )
    if unchanged:
        await _forget_file(session, workspace, path)
        return PromptEditRead(path=path, edited=False, size=len(data))
    assert workspace is not None
    return (await save_prompt_files(session, storage, workspace, repo, {path: data}))[0]


async def save_prompt_files(
    session: AsyncSession,
    storage: ObjectStorage,
    workspace: PromptWorkspace,
    repo: RepoPrompts,
    contents: Mapping[str, bytes],
) -> list[PromptEditRead]:
    """Batch declared file edits using an authorized repository and locked workspace."""
    for data in contents.values():
        _check_file_size(data)
    files = repo.files()
    if undeclared := contents.keys() - files.keys():
        path = next(iter(undeclared))
        raise WorkspaceInvalid(f"{path} is not a prompt file this repository declares")
    unchanged = {
        path for path, data in contents.items() if _blob_sha(data) == files[path].sha
    }
    values = []
    for path, data in contents.items():
        if path not in unchanged:
            stored = await storage.put_bytes(data)
            values.append(
                {
                    "workspace_id": workspace.workspace_id,
                    "path": path,
                    "digest": stored.digest,
                    "size_bytes": len(data),
                    "base_blob_sha": files[path].sha,
                    "updated_at": sa.func.now(),
                }
            )
    removed = []
    if unchanged:
        removed = list(
            await session.scalars(
                sa.delete(PromptWorkspaceFile)
                .where(
                    PromptWorkspaceFile.workspace_id == workspace.workspace_id,
                    PromptWorkspaceFile.path.in_(unchanged),
                )
                .returning(PromptWorkspaceFile.path)
            )
        )
    if values:
        statement = pg_insert(PromptWorkspaceFile).values(values)
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=["workspace_id", "path"],
                set_={
                    key: statement.excluded[key]
                    for key in values[0]
                    if key != "workspace_id"
                },
            )
        )
    if values or removed:
        workspace.content_revision += 1
    return [
        PromptEditRead(path=path, edited=path not in unchanged, size=len(data))
        for path, data in contents.items()
    ]


async def _forget_file(
    session: AsyncSession, workspace: PromptWorkspace | None, path: str
) -> None:
    """Drop the workspace's edit of a skill or template file, if it has one."""
    if workspace is not None:
        removed = await session.scalar(
            sa.delete(PromptWorkspaceFile)
            .where(
                PromptWorkspaceFile.workspace_id == workspace.workspace_id,
                PromptWorkspaceFile.path == path,
            )
            .returning(PromptWorkspaceFile.path)
        )
        if removed is not None:
            workspace.content_revision += 1


@_admitted_prompt_file
async def discard_prompt_file(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    benchmark_id: UUID,
    path: str,
    *,
    recovery: PromptRecoveryPrecondition | None = None,
) -> None:
    """Return *path* to its committed content: an instruction's draft is written back
    to the committed text, and any other file's edit is dropped."""
    base = await load_base(session, principal, benchmark_id, writable=True)
    retained = await _retained_instruction(session, storage, principal, base, path)
    _require_recovery_identity(retained, recovery)
    task = (
        retained.location
        if retained
        else await instruction_location(session, storage, principal, base, path)
    )
    workspace = (
        retained.workspace
        if retained
        else await synchronize_workspace(session, storage, principal, base)
    )
    if task is None:
        await _forget_file(session, workspace, path)
        return
    if workspace is not None:
        folder, task_id, path = task
        text = await _committed_instruction_text(
            storage, await session.get_one(Task, task_id), path
        )
        with _authoring_refusals():
            await _set_instruction(
                session,
                storage,
                principal,
                workspace,
                folder,
                task_id,
                path,
                text,
                retained_revision=retained.revision_id if retained else None,
            )


async def _once(data: bytes) -> AsyncIterator[bytes]:
    """*data* as one chunk of a stream."""
    yield data


@_admitted_prompt_file
async def read_prompt_file(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    github: GithubApp,
    benchmark_id: UUID,
    path: str,
    *,
    recovery: PromptRecoveryPrecondition | None = None,
) -> AsyncIterator[bytes]:
    """Read current edits or committed bytes from an authorized repository."""
    base = await load_base(session, principal, benchmark_id)
    retained = await _retained_instruction(session, storage, principal, base, path)
    _require_recovery_identity(retained, recovery)
    task = (
        retained.location
        if retained
        else await instruction_location(session, storage, principal, base, path)
    )
    if task is not None:
        workspace = (
            retained.workspace
            if retained
            else await synchronize_workspace(session, storage, principal, base)
        )
        if retained is not None:
            with _authoring_refusals():
                revision = await session.get_one(DraftRevision, retained.revision_id)
                try:
                    file = await read_draft_revision_file(storage, revision, task[2])
                    text = file.content
                except AuthoringNotFound:
                    text = ""
        else:
            text = await instruction_text(session, storage, principal, workspace, *task)
        return _once(text.encode())
    repo = await open_repo(session, base, github)
    entry = repo.files().get(path)
    if entry is None:
        raise WorkspaceInvalid(f"{path} is not a prompt file this repository declares")
    workspace = await synchronize_workspace(session, storage, principal, base)
    edit = (await _edited_files(session, workspace)).get(path)
    if edit is not None:
        return stored_chunks(storage, edit.digest, edit.size_bytes)
    return github.blob(repo.token, base.source.full_name, entry.sha)


@dataclass(frozen=True, slots=True)
class ArchiveMember:
    """One file of a skill archive: path, size, mode, and a reader of its bytes."""

    path: str
    size: int
    mode: int
    source: Callable[[], AsyncGenerator[bytes]]


async def overlay_archive(members: Sequence[ArchiveMember]) -> AsyncIterator[bytes]:
    """The members as a `.tar.gz` made while it is read, one chunk of one file in
    memory at a time; a file that is not its stated size is refused."""
    gzip = zlib.compressobj(wbits=31)
    for member in members:
        info = tarfile.TarInfo(member.path)
        info.size, info.mode = member.size, member.mode
        yield gzip.compress(info.tobuf(tarfile.PAX_FORMAT))
        written = 0
        async with aclosing(member.source()) as chunks:
            async for chunk in chunks:
                written += len(chunk)
                if written > member.size:
                    break
                yield gzip.compress(chunk)
        if written != member.size:
            raise WorkspaceRefused(
                f"{member.path} is not the {member.size} bytes its tree lists"
            )
        yield gzip.compress(b"\0" * (-member.size % tarfile.BLOCKSIZE))
    yield gzip.compress(b"\0" * 2 * tarfile.BLOCKSIZE) + gzip.flush()


def _refuse_links(tree: list[TreeEntry], folders: list[str]) -> None:
    """Links and submodules in a skill folder would be dropped or followed, so a skill
    holding one is not built."""
    odd = sorted(
        e.path
        for e in tree
        if e.kind != "tree"
        and e.mode not in REGULAR_MODES
        and any(e.path.startswith(f"{folder}/") for folder in folders)
    )
    if odd:
        raise WorkspaceInvalid(
            "links and submodules cannot be part of a skill: " + ", ".join(odd)
        )


def skill_source_paths(folders: Mapping[str, list[TreeEntry]]) -> dict[str, str]:
    """Map canonical overlay paths to repository files, refusing ambiguous names."""
    names: set[str] = set()
    paths: dict[str, str] = {}
    for folder, files in folders.items():
        name = folder.rpartition("/")[2]
        if name in names:
            raise WorkspaceInvalid(
                f"two skill folders are both named {name}; "
                "rename one or disable it in Prompts"
            )
        names.add(name)
        paths.update(
            (f"{name}/{entry.path[len(folder) + 1 :]}", entry.path) for entry in files
        )
    return paths


def _skill_members(
    github: GithubApp,
    repo: RepoPrompts,
    storage: ObjectStorage,
    full_name: str,
    folders: Mapping[str, list[TreeEntry]],
    edits: Mapping[str, PromptWorkspaceFile],
) -> list[ArchiveMember]:
    """Every file of the skill folders, an edited one read from the content store and
    the rest from GitHub, laid out as the overlay's top-level skill folders."""
    members: list[ArchiveMember] = []
    paths = {source: path for path, source in skill_source_paths(folders).items()}
    for files in folders.values():
        for entry in files:
            edit = edits.get(entry.path)
            source = (
                partial(stored_chunks, storage, edit.digest, edit.size_bytes)
                if edit
                else partial(github.blob, repo.token, full_name, entry.sha)
            )
            members.append(
                ArchiveMember(
                    paths[entry.path],
                    edit.size_bytes if edit else entry.size,
                    REGULAR_MODES[entry.mode],
                    source,
                )
            )
    return members


async def _build_overlay(
    session: AsyncSession,
    storage: ObjectStorage,
    owner_id: str,
    label: str,
    members: list[ArchiveMember],
    key_prefix: str,
    *,
    preserve_transaction: bool = False,
) -> SkillOverlay:
    """Store the complete skill tree, retaining caller locks only when requested.
    Ordinary Prompts overlay builds retain their commit-before-stream behavior."""
    # Refinement retains its locks and rolls every overlay back on later refusal.
    if not preserve_transaction:
        await session.commit()
    try:
        row = await store_skill_overlay(
            session,
            storage,
            overlay_archive(members),
            owner_id=owner_id,
            label=label,
            key_prefix=key_prefix,
            preserve_transaction=preserve_transaction,
        )
    except (UploadRefused, TooLarge) as exc:
        raise WorkspaceInvalid(str(exc)) from exc
    if not preserve_transaction:
        await session.commit()
    return row


async def build_overlays(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    github: GithubApp,
    benchmark_id: UUID,
    *,
    key_prefix: str,
    preserve_transaction: bool = False,
) -> PromptOverlaysRead:
    """The committed and edited skill overlays; the edited one is the committed one
    when no skill file is edited, and a repository with no skills has neither."""
    base = await load_base(session, principal, benchmark_id, writable=True)
    workspace = None
    if preserve_transaction:
        workspace = await synchronize_workspace(
            session, storage, principal, base, create=True
        )
    repo = await open_repo(session, base, github)
    folders = skill_files(repo.tree, repo.prompts.skills)
    if not folders:
        return PromptOverlaysRead()
    _refuse_links(repo.tree, list(folders))
    if workspace is None:
        workspace = await synchronize_workspace(
            session, storage, principal, base, create=True
        )
    assert workspace is not None
    in_skills = {e.path for files in folders.values() for e in files}
    edits = {
        path: edit
        for path, edit in (await _edited_files(session, workspace)).items()
        if path in in_skills
    }
    owner_id, name = base.benchmark.owner_id, base.benchmark.name
    full_name, commit = base.source.full_name, base.imported.commit_sha
    workspace_id, committed_id = workspace.workspace_id, None
    if workspace.committed_commit == commit:
        committed_id = workspace.committed_overlay_id
    if committed_id is None:
        members = _skill_members(github, repo, storage, full_name, folders, {})
        row = await _build_overlay(
            session,
            storage,
            owner_id,
            f"committed prompts of {name}"[:200],
            members,
            key_prefix,
            preserve_transaction=preserve_transaction,
        )
        committed_id = row.overlay_id
        workspace = await session.get_one(PromptWorkspace, workspace_id)
        workspace.committed_overlay_id, workspace.committed_commit = (
            committed_id,
            commit,
        )
        await session.flush()
    edited_id = committed_id
    if edits:
        members = _skill_members(github, repo, storage, full_name, folders, edits)
        row = await _build_overlay(
            session,
            storage,
            owner_id,
            f"edited prompts of {name}"[:200],
            members,
            key_prefix,
            preserve_transaction=preserve_transaction,
        )
        edited_id = row.overlay_id
    return PromptOverlaysRead(
        committed_overlay_id=committed_id, edited_overlay_id=edited_id
    )


def _edited_text(edit: InstructionsEdit, current: str) -> tuple[str, str]:
    """*current* with the bulk edit applied, and why it is unchanged when it is."""
    if edit.op == "append":
        # Compared before joining, so a retried append adds nothing the second time.
        if current.rstrip("\n").endswith(edit.text.strip("\n")):
            return current, "already ends with that text"
        appended = current.rstrip("\n") + "\n\n" + edit.text.strip("\n") + "\n"
        if len(appended.encode()) > MAX_FILE_BYTES:
            return current, f"the edit would make it larger than {MAX_FILE_BYTES} bytes"
        return appended, ""
    if edit.old == edit.new:
        return current, "the replacement is the same as the text it replaces"
    if edit.old not in current:
        return current, "the text to replace is not in this instruction"
    # Sized in UTF-8 bytes before it is built, as the draft write caps it.
    step = len(edit.new.encode()) - len(edit.old.encode())
    grown = len(current.encode()) + current.count(edit.old) * step
    if grown > MAX_FILE_BYTES:
        return current, f"the edit would make it larger than {MAX_FILE_BYTES} bytes"
    return current.replace(edit.old, edit.new), ""


async def _edit_one(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    workspace: PromptWorkspace,
    edit: InstructionsEdit,
    folder: str,
    task_id: UUID,
) -> InstructionOutcome:
    """Apply a bulk edit to one task's instruction, or say why it stays as it is."""
    current = await instruction_text(
        session, storage, principal, workspace, folder, task_id
    )
    text, unchanged = _edited_text(edit, current)
    if unchanged:
        row = await session.get(PromptWorkspaceDraft, (workspace.workspace_id, folder))
    else:
        with _authoring_refusals():
            row = await _set_instruction(
                session,
                storage,
                principal,
                workspace,
                folder,
                task_id,
                INSTRUCTION_FILE,
                text,
            )
    return InstructionOutcome(
        task_id=task_id,
        path=f"{folder}/{INSTRUCTION_FILE}",
        edited=row is not None,
        reason=unchanged or None,
        draft_id=row.draft_id if row else None,
    )


async def _declared_bulk_roots(
    storage: ObjectStorage,
    manifests: dict[UUID, tuple[LayerEntry, ...]],
    budget: ManifestReadBudget,
) -> dict[UUID, bool]:
    """Reuse root eligibility for identical configs and root file kinds."""
    decisions: dict[tuple[LayerEntry | None, bool | None, int | None], bool] = {}
    roots = {}
    for task_id, entries in manifests.items():
        config = next((entry for entry in entries if entry.path == "task.toml"), None)
        root = next(
            (entry for entry in entries if entry.path == INSTRUCTION_FILE), None
        )
        # Harbor root eligibility reads task.toml and the root file kind, not its bytes.
        # Verified manifests reject symlinks; Harbor decides each key.
        key = (config, root.directory if root else None, root.mode if root else None)
        if key not in decisions:
            decisions[key] = INSTRUCTION_FILE in await instruction_paths(
                storage, entries, budget=budget
            )
        roots[task_id] = decisions[key]
    return roots


async def edit_instructions(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    benchmark_id: UUID,
    edit: InstructionsEdit,
) -> InstructionsEditRead:
    """Apply one replace or append to each selected task's instruction through its
    draft, all or none; a task it leaves as it was is reported and gets no draft."""
    base = await load_base(session, principal, benchmark_id, writable=True)
    members = {
        task_id: folder for folder, task_id, _, _ in await task_rows(session, base)
    }
    unknown = [str(t) for t in dict.fromkeys(edit.task_ids) if t not in members]
    if unknown:
        raise WorkspaceInvalid("not tasks of this benchmark: " + ", ".join(unknown))
    selected = list(dict.fromkeys(edit.task_ids))
    budget = ManifestReadBudget(remaining=listing_limits.MAX_MANIFEST_READ_BYTES)
    manifests = await read_visible_task_manifests(
        session, storage, principal, selected, budget=budget
    )
    roots = await _declared_bulk_roots(storage, manifests, budget)
    for task_id in selected:
        if not roots[task_id]:
            raise WorkspaceInvalid(
                f"{members[task_id]}/{INSTRUCTION_FILE} "
                "is not an instruction this task declares"
            )
    workspace = await synchronize_workspace(
        session, storage, principal, base, create=True
    )
    assert workspace is not None
    async with session.begin_nested():
        items = [
            await _edit_one(
                session, storage, principal, workspace, edit, members[task_id], task_id
            )
            for task_id in selected
        ]
    return InstructionsEditRead(items=items)


async def prompt_tree(
    session: AsyncSession, principal: Principal, benchmark_id: UUID, github: GithubApp
) -> PromptTreeRead:
    """The repository's folders and files at the imported commit, to pick from."""
    base = await load_base(session, principal, benchmark_id)
    repo = await open_repo(session, base, github)
    return PromptTreeRead(
        commit=base.imported.commit_sha,
        entries=[
            PromptTreeEntry(
                path=entry.path,
                kind="folder" if entry.kind == "tree" else "file",
                size=entry.size,
            )
            for entry in sorted(repo.tree, key=_path)
            if entry.kind in ("tree", "blob")
        ],
    )


def _checked_picks(tree: list[TreeEntry], picks: PromptPicks) -> Prompts:
    """*picks* as prompts, once each skill names a folder and each file a file (or a
    glob matching one) of *tree*; `WorkspaceInvalid` names the first that does not."""
    try:
        chosen = prompts_from_picks(picks.skills, picks.files)
    except ValidationError as exc:
        raise WorkspaceInvalid(
            f"not a repository path: {exc.errors()[0]['msg']}"
        ) from exc
    folders = {entry.path for entry in tree if entry.kind == "tree"}
    files = [entry.path for entry in _regular(tree)]
    for folder in chosen.skills:
        if folder not in folders:
            raise WorkspaceInvalid(f"{folder} is not a folder of the imported commit")
    for pattern in chosen.files:
        if not any(_glob_matches(pattern, path) for path in files):
            raise WorkspaceInvalid(f"{pattern} names no file of the imported commit")
    return chosen


async def set_picks(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    benchmark_id: UUID,
    github: GithubApp,
    picks: PromptPicks,
    *,
    prepared: RepoRead,
) -> None:
    """Store the owner's picked prompts in place of the manifest's `[prompts]`."""
    await lock_source(session, benchmark_id)
    await lock_source_import(session, benchmark_id)
    base = await load_base(
        session, principal, benchmark_id, writable=True, refresh=True
    )
    repo = await open_repo(session, base, github, prepared=prepared)
    chosen = _checked_picks(repo.tree, picks)
    members = await listed_task_rows(session, base)
    budget = ManifestReadBudget(remaining=listing_limits.MAX_MANIFEST_READ_BYTES)
    workspace = await synchronize_workspace(
        session,
        storage,
        principal,
        base,
        create=True,
        members={folder: task_id for folder, task_id, _, _ in members},
        budget=budget,
    )
    assert workspace is not None
    workspace.picked_skills = list(chosen.skills)
    workspace.picked_files = list(chosen.files)
    _forget_committed_overlay(workspace)


async def clear_picks(
    session: AsyncSession, principal: Principal, benchmark_id: UUID
) -> None:
    """Forget the owner's picks, so the manifest's `[prompts]` applies again."""
    await lock_source(session, benchmark_id)
    base = await load_base(session, principal, benchmark_id, writable=True)
    workspace = await _workspace(session, base, create=False)
    if workspace is not None:
        workspace.picked_skills = None
        workspace.picked_files = None
        _forget_committed_overlay(workspace)


def _forget_committed_overlay(workspace: PromptWorkspace) -> None:
    """Drop the cached committed overlay, which was built from the previous picks."""
    workspace.committed_overlay_id = None
    workspace.committed_commit = None


def _mirror_targets(
    repo: RepoPrompts, at_head: dict[str, TreeEntry], paths: list[str]
) -> dict[str, str]:
    """Each mirrored copy of an edited skill file, mapped to its edit: the same path in
    every `[prompts].mirrors` folder on main whose copy of the skill has `SKILL.md`."""
    if not repo.prompts.mirrors:
        return {}
    folders = list(skill_files(repo.tree, repo.prompts.skills))
    holders = sorted(
        path
        for path, entry in at_head.items()
        if entry.kind == "tree"
        and any(_glob_matches(pattern, path) for pattern in repo.prompts.mirrors)
    )
    targets: dict[str, str] = {}
    for path in paths:
        folder = next((f for f in folders if path.startswith(f + "/")), None)
        if folder is None:
            continue
        name, rest = folder.rpartition("/")[2], path[len(folder) + 1 :]
        for holder in holders:
            if f"{holder}/{name}/{SKILL_FILE}" in at_head:
                targets[f"{holder}/{name}/{rest}"] = path
    return targets


def _blob_id(data: bytes) -> str:
    """Git's object id for a blob of *data*, as GitHub's trees list it."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


async def _stored_blob_id(storage: ObjectStorage, digest: str, size: int) -> str:
    """Git's blob id of a stored object, hashed as it streams."""
    git = hashlib.sha1(b"blob %d\0" % size)
    async for chunk in stored_chunks(storage, digest, size):
        git.update(chunk)
    return git.hexdigest()


def _pull_link(workspace: PromptWorkspace | None) -> PromptPullRequestLink | None:
    """The pull request the workspace last pushed to, if any."""
    if workspace is None or workspace.pr_number is None:
        return None
    return PromptPullRequestLink(
        number=workspace.pr_number,
        url=workspace.pr_url or "",
        branch=workspace.pr_branch or "",
    )


async def push_pull_request(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    benchmark_id: UUID,
    github: GithubApp,
    code: str,
) -> PromptPullRequestRead:
    """Commit the edits as the owner and open the pull request, or add to the open one;
    the user token for *code* is revoked before this returns (okf prompt-workspaces)."""
    base = await load_base(session, principal, benchmark_id, writable=True)
    repo = await open_repo(session, base, github)
    workspace = await synchronize_workspace(session, storage, principal, base)
    edits = await _edited_files(session, workspace)
    drafts = await workspace_drafts(session, workspace)
    if workspace is None or not (edits or drafts):
        raise WorkspaceRefused("edit a prompt before opening a pull request")
    full_name, default = base.source.full_name, base.source.default_branch
    imported = {entry.path: entry.sha for entry in repo.tree}
    texts: dict[str, bytes] = {}
    for row in drafts:
        task = await session.get_one(Task, row.task_id)
        assert task.archive_digest is not None
        _, changed = await task_draft_changes(
            session, storage, row.task_id, row.draft_id
        )
        for path in changed:
            if not is_instruction_path(path):
                continue
            prompt_text = await instruction_text(
                session, storage, principal, workspace, row.path, row.task_id, path
            )
            if prompt_text != await _committed_instruction_text(storage, task, path):
                texts[f"{row.path}/{path}"] = prompt_text.encode()
    paths = sorted(edits) + list(texts)
    content = {path: _blob_id(data) for path, data in texts.items()}
    for path, edit in edits.items():
        content[path] = await _stored_blob_id(storage, edit.digest, edit.size_bytes)
    # The session stays open over the GitHub writes, as repo_imports.import_task does
    # over its reads: a push is one owner's click, so the 15-connection pool is not
    # at risk, and committing mid-push would split the pr_* update from its checks.
    try:
        async with github.user_session(code) as user:
            if user.user_id != base.source.github_user_id:
                raise WorkspaceRefused(
                    f"sign in to GitHub as the account that connected {full_name}"
                )
            head = await github.branch_head(repo.token, full_name, default)
            if head is None:
                raise WorkspaceRefused(f"{full_name} has no branch {default}")
            at_head = {
                e.path: e for e in await github.tree(repo.token, full_name, head)
            }
            upstream = {path: entry.sha for path, entry in at_head.items()}
            expected: dict[str, str | None] = {
                path: edit.base_blob_sha for path, edit in edits.items()
            }
            expected |= {
                path: imported.get(path) for path in paths if path not in edits
            }
            # An edit main already holds (its pull merged) has landed: not a conflict,
            # and not pushed again.
            pending = [path for path in paths if upstream.get(path) != content[path]]
            if not pending:
                raise WorkspaceRefused(
                    f"every edit is already on {default}; import the newest commit"
                )
            moved = [path for path in pending if upstream.get(path) != expected[path]]
            if moved:
                raise WorkspaceRefused(
                    f"changed on {default} since the import: {', '.join(moved)}; "
                    "import the newest commit and edit again"
                )
            current = None
            open_branch = workspace.pr_branch
            if workspace.pr_number is not None and open_branch:
                pull = await github.pull(user.token, full_name, workspace.pr_number)
                if pull.state == "open":
                    tip = await github.branch_head(user.token, full_name, open_branch)
                    current = (pull, tip, open_branch) if tip is not None else None
            # Main's mode wins over the import's, so an upstream chmod is not undone.
            modes = {entry.path: entry.mode for entry in repo.tree}
            modes |= {path: entry.mode for path, entry in at_head.items()}
            files: dict[str, tuple[str | None, str]] = {}
            for path in pending:
                stored = edits.get(path)
                chunks = (
                    stored_chunks(storage, stored.digest, stored.size_bytes)
                    if stored is not None
                    else _once(texts[path])
                )
                sha = await github.create_blob(user.token, full_name, chunks)
                files[path] = (sha, modes.get(path, "100644"))
            mirrored = _mirror_targets(
                repo, at_head, [p for p in pending if p in edits]
            )
            for target, source in mirrored.items():
                files[target] = (files[source][0], modes.get(target, files[source][1]))
            written = pending + sorted(mirrored)
            # An update builds on the branch tip, keeping others' commits to other paths
            # (a pending path takes the owner's latest edit); a path the last push wrote
            # that is no longer edited takes main's copy.
            if current is not None:
                for path in sorted(set(workspace.pr_paths or []) - set(written)):
                    entry = at_head.get(path)
                    files[path] = (entry.sha, entry.mode) if entry else (None, "100644")
            tree = await github.create_tree(
                user.token,
                full_name,
                await github.commit_tree(
                    user.token, full_name, current[1] if current else head
                ),
                files,
            )
            message = f"Edit prompts from {base.benchmark.name}"
            if current is not None:
                pull, tip, pull_branch = current
                commit = await github.create_commit(
                    user.token, full_name, message, tree, tip
                )
                await github.move_branch(user.token, full_name, pull_branch, commit)
            else:
                commit = await github.create_commit(
                    user.token, full_name, message, tree, head
                )
                pull_branch = f"ge/prompts/{str(benchmark_id)[:8]}-{commit[:7]}"
                await github.create_branch(user.token, full_name, pull_branch, commit)
                try:
                    pull = await github.open_pull(
                        user.token,
                        full_name,
                        pull_branch,
                        default,
                        f"Prompt edits from {base.benchmark.name}",
                        "Edited on general-environments:\n\n"
                        + "\n".join(f"- `{path}`" for path in pending),
                    )
                except BaseException:
                    # No pull points at the branch, so it goes too; a retry makes a
                    # new one rather than leaving one behind per attempt.
                    with suppress(httpx.HTTPError, GithubWriteRefused):
                        await github.delete_branch(user.token, full_name, pull_branch)
                    raise
                workspace.pr_base_commit = head
    except (GithubWriteRefused, GithubBranchExists) as exc:
        raise WorkspaceRefused(str(exc)) from exc
    except GithubNotFastForward as exc:
        raise WorkspaceRefused(
            "the pull request's branch moved on GitHub; push again to build on it"
        ) from exc
    workspace.pr_number, workspace.pr_url = pull.number, pull.url
    workspace.pr_branch, workspace.pr_paths = pull_branch, written
    return PromptPullRequestRead(
        number=pull.number,
        url=pull.url,
        branch=pull_branch,
        commit=commit,
        files=written,
    )
