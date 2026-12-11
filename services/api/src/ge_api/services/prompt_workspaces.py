"""A repository benchmark's prompt workspace: the prompts its repository declares at
the imported commit, and the edits the owner keeps on the platform before committing."""

from __future__ import annotations

import hashlib
import posixpath
import tarfile
import zlib
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Callable,
    Mapping,
    Sequence,
)
from contextlib import aclosing, nullcontext, suppress
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from functools import partial
from uuid import UUID

import httpx
import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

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
    PromptTaskRead,
    PromptTreeEntry,
    PromptTreeRead,
    PromptViewRead,
    PromptViewWrite,
)
from ge_api.services import prompt_instruction_recovery as instruction_recovery
from ge_api.services.authoring import (
    MAX_FILE_BYTES,
    AuthoringNotFound,
    get_draft,
    read_draft_revision_file,
)
from ge_api.services.bundle_stream import UploadRefused
from ge_api.services.prompt_discovery import (
    PromptSourceIdentity,
    RepoRead,
    RepoReadInput,
    WorkspaceBase,
    WorkspaceInvalid,
    WorkspaceNotFound,
    WorkspaceRefused,
    fetch_repo_read,
    keep_import_tree,
    load_base,
    lock_source,
    lock_source_import,
    prepare_repo_read,
    prompts_from_picks,
    read_prompt_source_identity,
    read_repo,
    refuse_unread_manifests,
    revalidate_repo_read,
)
from ge_api.services.prompt_instruction_recovery import (
    RetainedInstruction,
    authoring_refusals,
    base_instruction_text,
    committed_instruction_text,
    instruction_text,
    require_recovery_identity,
    set_instruction,
)
from ge_api.services.prompt_task_listing import (
    INSTRUCTION_FILE,
    instruction_location,
    instruction_paths,
    list_prompt_tasks,
    listed_task_rows,
    retained_instruction_files,
    task_draft_changes,
    task_rows,
    workspace_drafts,
)
from ge_api.services.prompt_task_listing import inspect_task_draft as inspect_task_draft
from ge_api.services.repo_blobs import blob_sha as _blob_sha
from ge_api.services.repo_blobs import committed_blob, kept_blobs
from ge_api.services.repo_imports import name_import
from ge_api.services.skill_overlays import (
    overlay_record,
    own_overlay_like,
    store_skill_overlay,
)
from ge_api.services.task_tree import (
    MAX_CONCURRENT_MANIFEST_READS,
    ManifestReadBudget,
    read_visible_task_digests,
)
from ge_api.settings import PRODUCT_NAME
from ge_cli_core.repo_manifest import Prompts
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
from ge_core.ports.storage import ObjectStorage, StoredObject
from ge_core.repo_tasks import REGULAR_MODES
from ge_core.run_plugins import (
    SkillSpec,
    parse_skill_manifest,
    skill_layout,
    version_file,
)
from ge_core.storage_stream import TooLarge, stored_chunks

__all__ = [
    "is_instruction_path",
    "PromptSourceIdentity",
    "read_prompt_source_identity",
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
    "read_prompt_file",
    "save_prompt_file",
    "save_prompt_files",
    "skill_source_paths",
]


@dataclass(frozen=True, slots=True)
class Skill:
    """One skill as its task image bakes it: its source blobs, the overlay path of each,
    and a `VERSION` file when a plugin manifest makes one."""

    name: str
    files: list[TreeEntry]
    #: Each source path in the repository, mapped to its path in the overlay.
    baked: dict[str, str]
    #: The repository folders the skill spans, for the link check.
    folders: tuple[str, ...]
    version: bytes | None = None


@dataclass(frozen=True, slots=True)
class RepoPrompts:
    """The repository at the base commit, read once under the owner's access."""

    token: str
    tree: list[TreeEntry]
    prompts: Prompts
    #: The prompts are the owner's picks rather than the manifest's `[prompts]`.
    picked: bool = False
    #: Each `plugin.toml` at or above a declared or picked skill root, by path, as text.
    plugins: Mapping[str, str] = field(default_factory=dict)

    def skills(self) -> dict[str, Skill]:
        """Every declared skill by folder, each laid out as its task image bakes it."""
        return {
            folder: self._plugin_skill(folder) or _plain_skill(folder, files)
            for folder, files in skill_files(self.tree, self.prompts.skills).items()
        }

    def _plugin_skill(self, folder: str) -> Skill | None:
        """The skill a `plugin.toml` above *folder* makes of its `SKILL.md`, or None."""
        parts = folder.split("/")
        for end in range(len(parts) - 1, -1, -1):
            root = "/".join(parts[:end])
            text = self.plugins.get(f"{root}/plugin.toml" if root else "plugin.toml")
            parsed = parse_skill_manifest(text) if text is not None else None
            if parsed is None:
                continue
            spec, version = parsed
            # Review (PR 1447, an entry with `..` read as a plain skill) does not hold
            # for any plugin: each entry is `src/plugin/skills/<name>/SKILL.md`, in
            # the normalized form the tree uses.
            if _joined(root, spec.entry) == f"{folder}/{SKILL_FILE}":
                return self._baked_skill(root, spec, version)
        return None

    def _baked_skill(self, root: str, spec: SkillSpec, version: str) -> Skill:
        """The plugin's `skill_layout` read from the repository tree."""
        blobs = {e.path: e for e in _regular(self.tree)}

        def listing(folder: str) -> list[str]:
            """The files under one of the skill's folders, relative to it."""
            prefix = _joined(root, folder) + "/"
            return [p[len(prefix) :] for p in blobs if p.startswith(prefix)]

        files: list[TreeEntry] = []
        baked: dict[str, str] = {}
        # Review (PR 1447, one source baked at two paths) does not hold here: no
        # plugin's includes overlap or hold its entry (run-analysis, skill-refinement:
        # `src/scripts` and `src/config` beside `src/plugin/skills`), so one path each.
        for relative, source in skill_layout(spec, listing).items():
            if source is not None and (entry := blobs.get(_joined(root, source))):
                files.append(entry)
                baked[entry.path] = f"{spec.name}/{relative}"
        folders = tuple(_joined(root, folder) for folder in spec.folders)
        entry_folder = _joined(root, spec.entry).rpartition("/")[0]
        return Skill(
            spec.name,
            sorted(files, key=_path),
            baked,
            (entry_folder, *folders),
            version_file(version),
        )

    def files(self) -> dict[str, TreeEntry]:
        """Every skill and template file the repository declares, by path."""
        skills = self.skills().values()
        held = {e.path for skill in skills for e in skill.files}
        found = {e.path: e for e in template_files(self.tree, self.prompts, held)}
        for skill in skills:
            found.update({e.path: e for e in skill.files})
        return found

    def skill_paths(self) -> set[str]:
        """Every skill file by path; only these enter a comparison's arms."""
        return {e.path for skill in self.skills().values() for e in skill.files}


def _joined(root: str, path: str) -> str:
    """*path* from the repository folder *root*, normalized, so a shared component's
    `../shared/<name>` names the tree path; refused when it leaves the repository."""
    joined = posixpath.normpath(f"{root}/{path}" if root else path)
    # Review (one bad root manifest refuses the whole Prompts read) does not hold:
    # the refusal names that manifest and path, and serving the rest would show a
    # skill whose baked component is silently missing.
    if joined == ".." or joined.startswith("../"):
        raise WorkspaceRefused(
            f"{path} in {root or 'the root'}/plugin.toml is outside the repository"
        )
    return joined


def _plain_skill(folder: str, files: list[TreeEntry]) -> Skill:
    """A skill that is its folder's files, each under the folder's name."""
    name = folder.rpartition("/")[2]
    baked = {e.path: f"{name}/{e.path[len(folder) + 1 :]}" for e in files}
    return Skill(name, files, baked, (folder,))


async def open_repo(
    session: AsyncSession,
    base: WorkspaceBase,
    github: GithubApp,
    principal: Principal,
    *,
    prepared: RepoRead | None = None,
) -> RepoPrompts:
    """Bind authorized remote data to revalidated rows in the caller transaction."""
    read = prepared or await read_repo(session, base, github, principal)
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
    await keep_import_tree(session, read, path)
    if report.status == "invalid":
        raise WorkspaceRefused(
            f"se.toml at {base.imported.commit_sha[:7]}: {report.reason}"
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
        refuse_unread_manifests(report.tree, chosen.skills, read.plugins)
        return RepoPrompts(
            read.token, report.tree, chosen, picked=True, plugins=read.plugins
        )
    return RepoPrompts(read.token, report.tree, prompts, plugins=read.plugins)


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


def template_files(
    tree: list[TreeEntry], prompts: Prompts, inside: set[str] | None = None
) -> list[TreeEntry]:
    """Files matching `[prompts].files` that no declared skill already holds (*inside*,
    else the plain skill folders' files)."""
    if inside is None:
        inside = {
            e.path
            for files in skill_files(tree, prompts.skills).values()
            for e in files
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
    if not base.can_edit:
        # Authoring keeps drafts from a View share, so it reads as if none were started.
        return None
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


@dataclass(frozen=True, slots=True)
class _PreparedWorkspaceSync:
    """Prepared listing members and the cache used for each separate migration."""

    members: Mapping[str, UUID]
    budget: ManifestReadBudget


async def synchronize_workspace(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    base: WorkspaceBase,
    *,
    create: bool = False,
    prepared: _PreparedWorkspaceSync | None = None,
) -> PromptWorkspace | None:
    """The workspace with its task drafts moved onto the benchmark's current import."""
    workspace = await _workspace(session, base, create=create)
    if workspace is not None and workspace.import_id != base.imported.import_id:
        members = (
            prepared.members
            if prepared is not None
            else {
                folder: task_id
                for folder, task_id, _, _ in await task_rows(session, base)
            }
        )
        budget = prepared.budget if prepared is not None else None
        for row in await workspace_drafts(session, workspace):
            with budget.working_set() if budget is not None else nullcontext():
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
    with authoring_refusals():
        await get_draft(session, principal, row.draft_id)
        old_task = await session.get_one(Task, row.task_id)
        assert old_task.archive_digest is not None
        changes: dict[str, str | None] = {}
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
        revision_id, edited = await task_draft_changes(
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
        revision = await session.get_one(DraftRevision, revision_id)
        text: str | None
        for path in declared:
            try:
                text = (await read_draft_revision_file(storage, revision, path)).content
            except AuthoringNotFound:
                text = None
            if text != await base_instruction_text(storage, old_task, path):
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
                await set_instruction(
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


async def list_prepared_prompts(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    benchmark_id: UUID,
    github: GithubApp,
    *,
    prepared: RepoRead,
) -> PromptListingRead:
    """Project a repository read the router fetched outside its transaction."""
    return await _list_prompts(
        session, storage, principal, benchmark_id, github, prepared=prepared
    )


async def discover_prompts(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    benchmark_id: UUID,
    github: GithubApp,
    *,
    prepared: RepoRead | None = None,
) -> tuple[PromptListingRead, PromptSourceIdentity]:
    """Return complete listings with the source identity held by their locks."""
    listing = await _list_prompts(
        session, storage, principal, benchmark_id, github, prepared=prepared
    )
    identity = await read_prompt_source_identity(session, benchmark_id)
    assert identity is not None
    return listing, identity


async def _list_prompts(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    benchmark_id: UUID,
    github: GithubApp,
    *,
    prepared: RepoRead | None = None,
) -> PromptListingRead:
    """Collect a complete prompt selection from one repository read."""
    if prepared is None:
        prepared = await read_repo(
            session,
            await load_base(session, principal, benchmark_id),
            github,
            principal,
        )
    await lock_source(session, benchmark_id)
    await lock_source_import(session, benchmark_id)
    base = await load_base(session, principal, benchmark_id, refresh=True)
    repo = await open_repo(session, base, github, principal, prepared=prepared)
    members = await listed_task_rows(session, base)
    budget = ManifestReadBudget()
    workspace, conflict = await _listing_workspace(
        session,
        storage,
        principal,
        base,
        {folder: task_id for folder, task_id, _, _ in members},
        budget,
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
            files=[_file_read(entry, edits) for entry in skill.files],
        )
        for folder, skill in repo.skills().items()
    ]
    templates = [
        _file_read(e, edits)
        for e in template_files(repo.tree, repo.prompts, repo.skill_paths())
    ]
    listed = {f.path for s in skills for f in s.files} | {f.path for f in templates}
    tree = {entry.path: entry for entry in repo.tree}
    tasks, legacy = await list_prompt_tasks(
        session, storage, principal, members, drafts, budget=budget
    )
    view = await read_view(session, principal, benchmark_id)
    skill_paths, instruction_paths, roots = tick_candidates(skills, tasks)
    view.open_paths = effective_prompt_paths(
        view, skill_paths, instruction_paths, skill_roots=roots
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
        view=view,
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
) -> tuple[PromptWorkspace | None, PromptRebaseConflictRead | None]:
    """Rollback only a legacy rebase conflict and return explicit old identities."""
    workspace = await _workspace(session, base, create=False)
    if workspace is None or workspace.import_id == base.imported.import_id:
        return workspace, None
    try:
        async with session.begin_nested():
            await synchronize_workspace(
                session,
                storage,
                principal,
                base,
                prepared=_PreparedWorkspaceSync(members, budget),
            )
    except _LegacyInstructionConflict as exc:
        workspace = await _workspace(session, base, create=False)
        assert workspace is not None
        with authoring_refusals():
            instructions = await retained_instruction_files(
                session, storage, principal, workspace, budget
            )
        assert instructions
        return workspace, PromptRebaseConflictRead(
            message=str(exc), import_id=workspace.import_id, instructions=instructions
        )
    return workspace, None


async def _retained_instruction(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    base: WorkspaceBase,
    path: str,
) -> RetainedInstruction | None:
    """Lock the workspace before resolving its exact retained instruction identity."""
    if path.rpartition("/")[2] != INSTRUCTION_FILE:
        return None
    return await instruction_recovery.retained_instruction(
        session,
        storage,
        principal,
        base,
        path,
        workspace=await _workspace(session, base, create=False),
    )


async def _locked_base(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    *,
    writable: bool = True,
) -> WorkspaceBase:
    """Authorize, then pin source and import before workspace or task mutation; a
    read (not *writable*) shares the pins with other reads."""
    await load_base(session, principal, benchmark_id, writable=writable)
    await lock_source(session, benchmark_id, shared=not writable)
    await lock_source_import(session, benchmark_id, shared=not writable)
    return await load_base(
        session, principal, benchmark_id, writable=writable, refresh=True
    )


def tick_candidates(
    skills: Sequence[PromptSkillRead], tasks: Sequence[PromptTaskRead]
) -> tuple[list[str], list[str], list[str]]:
    """Skill files, instruction files and skill roots a Prompts view ticks from."""
    return (
        [
            file.path
            for skill in skills
            for file in skill.files
            if not file.changed_upstream
        ],
        [path for task in tasks for path in task.instruction_paths],
        [skill.path for skill in skills],
    )


def initial_prompt_paths(
    skill_paths: Sequence[str],
    instruction_paths: Sequence[str],
    *,
    skill_roots: Sequence[str],
) -> list[str]:
    """Start with enabled skill entrypoints, or task instructions without skills."""
    entrypoints = {f"{root}/{SKILL_FILE}" for root in skill_roots}
    return [path for path in skill_paths if path in entrypoints] or list(
        instruction_paths
    )


def effective_prompt_paths(
    view: PromptViewRead,
    skill_paths: Sequence[str],
    instruction_paths: Sequence[str],
    *,
    skill_roots: Sequence[str],
) -> list[str]:
    """Honor saved selections, including empty views, before shared defaults."""
    return (
        list(view.open_paths)
        if view.saved
        else initial_prompt_paths(
            skill_paths, instruction_paths, skill_roots=skill_roots
        )
    )


async def read_view(
    session: AsyncSession, principal: Principal, benchmark_id: UUID
) -> PromptViewRead:
    """The caller's remembered ticks here; empty and unsaved without a row."""
    row = await session.get(
        PromptWorkspaceView, (principal.user_id, benchmark_id), populate_existing=True
    )
    if row is None:
        return PromptViewRead()
    return PromptViewRead(
        open_paths=list(row.open_paths),
        selected_task_ids=list(row.selected_task_ids),
        saved=True,
    )


async def lock_view(
    session: AsyncSession, principal: Principal, benchmark_id: UUID
) -> None:
    """Serialize Prompts saves with QA's partial view updates."""
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": f"prompt-view:{principal.user_id}:{benchmark_id}"},
    )


async def save_view(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    view: PromptViewWrite,
) -> PromptViewRead:
    """Replace the caller's ticks on a benchmark they can read; never shared."""
    await load_base(session, principal, benchmark_id)
    await lock_view(session, principal, benchmark_id)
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


def _check_file_size(data: bytes) -> None:
    """Refuse oversized prompt bytes before any storage or database write."""
    if len(data) > MAX_FILE_BYTES:
        raise WorkspaceInvalid(f"a prompt file is at most {MAX_FILE_BYTES} bytes")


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
    prepared: RepoPrompts | None = None,
) -> PromptEditRead:
    """Save declared prompt bytes through task drafts or the shared workspace.
    Approval may reuse a repository already authorized under its source lock."""
    _check_file_size(data)
    base = await _locked_base(session, principal, benchmark_id)
    retained = await _retained_instruction(session, storage, principal, base, path)
    require_recovery_identity(retained, recovery)
    if retained is not None:
        return await instruction_recovery.save_retained_instruction(
            session, storage, principal, retained, path, data
        )
    task = await instruction_location(session, storage, principal, base, path)
    if task is not None:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise WorkspaceInvalid(f"{path} is not UTF-8 text") from exc
        workspace = await synchronize_workspace(
            session, storage, principal, base, create=True
        )
        assert workspace is not None
        with authoring_refusals():
            row = await set_instruction(
                session,
                storage,
                principal,
                workspace,
                task.folder,
                task.task_id,
                task.path,
                text,
                retained_revision=task.retained_revision,
            )
        saved_draft_id = row.draft_id if row else None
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
    repo = prepared or await open_repo(session, base, github, principal)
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
    """Batch declared file edits using an authorized repository and locked workspace.
    A save onto no skill edit ends the issue link, however the last edit went."""
    for data in contents.values():
        _check_file_size(data)
    files = repo.files()
    if undeclared := contents.keys() - files.keys():
        path = next(iter(undeclared))
        raise WorkspaceInvalid(f"{path} is not a prompt file this repository declares")
    if not repo.skill_paths() & (await _edited_files(session, workspace)).keys():
        workspace.origin_issue_id = None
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
    base = await _locked_base(session, principal, benchmark_id)
    retained = await _retained_instruction(session, storage, principal, base, path)
    require_recovery_identity(retained, recovery)
    if retained is not None:
        await instruction_recovery.discard_retained_instruction(
            session, storage, principal, retained
        )
        return
    task = await instruction_location(session, storage, principal, base, path)
    workspace = await synchronize_workspace(session, storage, principal, base)
    if task is None:
        await _forget_file(session, workspace, path)
        return
    if workspace is not None:
        text = await committed_instruction_text(
            storage, await session.get_one(Task, task.task_id), task.path
        )
        with authoring_refusals():
            await set_instruction(
                session,
                storage,
                principal,
                workspace,
                task.folder,
                task.task_id,
                task.path,
                text,
                retained_revision=task.retained_revision,
            )


async def _once(data: bytes) -> AsyncGenerator[bytes]:
    """*data* as one chunk of a stream."""
    yield data


async def read_prompt_file(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    github: GithubApp,
    benchmark_id: UUID,
    path: str,
    *,
    recovery: PromptRecoveryPrecondition | None = None,
    prepared: RepoPrompts | None = None,
    committed_blobs: Mapping[str, StoredObject] | None = None,
) -> AsyncGenerator[bytes]:
    """Read current edits or committed bytes from an authorized repository."""
    base = await _locked_base(session, principal, benchmark_id, writable=False)
    retained = await _retained_instruction(session, storage, principal, base, path)
    require_recovery_identity(retained, recovery)
    if retained is not None:
        text = await instruction_recovery.read_retained_instruction(
            session, storage, retained
        )
        return _once(text.encode())
    task = await instruction_location(session, storage, principal, base, path)
    if task is not None:
        workspace = await synchronize_workspace(session, storage, principal, base)
        text = await instruction_text(
            session,
            storage,
            principal,
            workspace,
            task.folder,
            task.task_id,
            task.path,
            missing_as_empty=True,
        )
        return _once(text.encode())
    repo = prepared or await open_repo(session, base, github, principal)
    entry = repo.files().get(path)
    if entry is None:
        raise WorkspaceInvalid(f"{path} is not a prompt file this repository declares")

    async def committed_bytes() -> AsyncGenerator[bytes]:
        """The committed file, copied into CAS on its first read."""
        return await committed_blob(
            session,
            storage,
            github,
            repo.token,
            base.source.full_name,
            base.source.source_id,
            entry,
        )

    # A first read of an unedited file copies its blob before the workspace row lock,
    # so it holds up no other read of this benchmark.
    edited = await session.scalar(
        sa.select(PromptWorkspaceFile.path)
        .join(PromptWorkspace)
        .where(
            PromptWorkspace.benchmark_id == base.benchmark.benchmark_id,
            PromptWorkspaceFile.path == path,
        )
    )
    early = None if committed_blobs is not None or edited else await committed_bytes()
    workspace = await synchronize_workspace(session, storage, principal, base)
    edit = (await _edited_files(session, workspace)).get(path)
    if edit is not None:
        if early is not None:
            await early.aclose()
        return stored_chunks(storage, edit.digest, edit.size_bytes)
    if committed_blobs is None:
        return early if early is not None else await committed_bytes()
    if entry.sha not in committed_blobs:
        raise WorkspaceRefused("Prepared prompt base is unavailable; retry the request")
    stored = committed_blobs[entry.sha]
    return stored_chunks(storage, stored.digest, stored.size_bytes)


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


def skill_source_paths(skills: Mapping[str, Skill]) -> dict[str, str]:
    """Map canonical overlay paths to repository files, refusing ambiguous names."""
    _one_skill_per_name(skills)
    return {
        overlay: source
        for skill in skills.values()
        for source, overlay in skill.baked.items()
    }


def _one_skill_per_name(skills: Mapping[str, Skill]) -> None:
    """Refuse two skills of one name, whose overlay paths would collide."""
    names: set[str] = set()
    for skill in skills.values():
        if skill.name in names:
            raise WorkspaceInvalid(
                f"two skill folders are both named {skill.name}; "
                "rename one or disable it in Prompts"
            )
        names.add(skill.name)


def _members_digest(skills: Mapping[str, Skill]) -> str:
    """A digest of the overlay paths, blob shas and `VERSION` the committed overlay is
    built from, so a change to any of them rebuilds a cached one."""
    rows = sorted(
        (skill.baked[e.path], e.sha) for skill in skills.values() for e in skill.files
    )
    versions = sorted(
        (skill.name, skill.version.hex())
        for skill in skills.values()
        if skill.version is not None
    )
    return hashlib.sha256(repr((rows, versions)).encode()).hexdigest()


def _skill_members(
    github: GithubApp,
    repo: RepoPrompts,
    storage: ObjectStorage,
    full_name: str,
    skills: Mapping[str, Skill],
    edits: Mapping[str, PromptWorkspaceFile],
    kept: Mapping[str, StoredObject],
) -> list[ArchiveMember]:
    """Every skill file as the overlay's top-level folders: edits and kept blobs from
    the content store, the rest from GitHub."""
    _one_skill_per_name(skills)
    members: list[ArchiveMember] = []
    for skill in skills.values():
        for entry in skill.files:
            edit = edits.get(entry.path)
            copy = kept.get(entry.sha)
            source = (
                partial(stored_chunks, storage, edit.digest, edit.size_bytes)
                if edit
                else partial(stored_chunks, storage, copy.digest, copy.size_bytes)
                if copy
                else partial(github.blob, repo.token, full_name, entry.sha)
            )
            members.append(
                ArchiveMember(
                    skill.baked[entry.path],
                    edit.size_bytes if edit else entry.size,
                    REGULAR_MODES[entry.mode],
                    source,
                )
            )
        if skill.version is not None:
            version = skill.version
            members.append(
                ArchiveMember(
                    f"{skill.name}/VERSION",
                    len(version),
                    REGULAR_MODES["100644"],
                    partial(_once, version),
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
    # A revocation may land after this commit, and that is fine: the overlay is the
    # caller's own copy of what they could read, and a launch rechecks Edit itself.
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
    prepared: RepoRead | None = None,
) -> PromptOverlaysRead:
    """The committed and edited skill overlays; the edited one is the committed one
    when no skill file is edited, and a repository with no skills has neither."""
    # Refinement callers retain source/import locks from prompt_snapshot.
    base = (
        await load_base(session, principal, benchmark_id, writable=True, refresh=True)
        if preserve_transaction
        else await _locked_base(session, principal, benchmark_id)
    )
    workspace = None
    if preserve_transaction:
        workspace = await synchronize_workspace(
            session, storage, principal, base, create=True
        )
    repo = await open_repo(session, base, github, principal, prepared=prepared)
    folders = repo.skills()
    if not folders:
        return PromptOverlaysRead()
    _refuse_links(repo.tree, [f for skill in folders.values() for f in skill.folders])
    if workspace is None:
        workspace = await synchronize_workspace(
            session, storage, principal, base, create=True
        )
    assert workspace is not None
    in_skills = repo.skill_paths()
    edits = {
        path: edit
        for path, edit in (await _edited_files(session, workspace)).items()
        if path in in_skills
    }
    owner_id, name = principal.user_id, base.benchmark.name
    full_name, commit = base.source.full_name, base.imported.commit_sha
    kept = await kept_blobs(
        session,
        base.source.source_id,
        [entry.sha for skill in folders.values() for entry in skill.files],
    )
    workspace_id, committed_id = workspace.workspace_id, None
    origin_issue_id = workspace.origin_issue_id if edits else None
    digest = _members_digest(folders)
    if (
        workspace.committed_commit == commit
        and workspace.committed_members == digest
        and workspace.committed_overlay_id
    ):
        # It may be another builder's, and a launch reads only its caller's overlays.
        # An admin may launch any of them, so an admin's build keeps the builder's row.
        cached = await session.get_one(SkillOverlay, workspace.committed_overlay_id)
        committed_id = await own_overlay_like(
            session, principal, overlay_record(cached)
        )
    if committed_id is None:
        members = _skill_members(github, repo, storage, full_name, folders, {}, kept)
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
        refreshed = await session.get_one(PromptWorkspace, workspace_id)
        refreshed.committed_overlay_id, refreshed.committed_commit = (
            committed_id,
            commit,
        )
        refreshed.committed_members = digest
        await session.flush()
    edited_id = committed_id
    if edits:
        members = _skill_members(github, repo, storage, full_name, folders, edits, kept)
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
        committed_overlay_id=committed_id,
        edited_overlay_id=edited_id,
        origin_issue_id=origin_issue_id,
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
        with authoring_refusals():
            row = await set_instruction(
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


async def _bulk_root_batch(
    storage: ObjectStorage,
    selected: list[UUID],
    digests: dict[UUID, str],
    budget: ManifestReadBudget,
) -> dict[UUID, bool]:
    """Retain only root decisions after checking one batch's full task inputs."""
    with budget.working_set():
        entries = await budget.read(storage, [digests[task_id] for task_id in selected])
        manifests = {task_id: entries[digests[task_id]] for task_id in selected}
        return await _declared_bulk_roots(storage, manifests, budget)


async def edit_instructions(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    benchmark_id: UUID,
    edit: InstructionsEdit,
) -> InstructionsEditRead:
    """Apply one replace or append to each selected task's instruction through its
    draft, all or none; a task it leaves as it was is reported and gets no draft."""
    base = await _locked_base(session, principal, benchmark_id)
    members = {
        task_id: folder for folder, task_id, _, _ in await task_rows(session, base)
    }
    unknown = [str(t) for t in dict.fromkeys(edit.task_ids) if t not in members]
    if unknown:
        raise WorkspaceInvalid("not tasks of this benchmark: " + ", ".join(unknown))
    selected = list(dict.fromkeys(edit.task_ids))
    budget = ManifestReadBudget()
    digests = await read_visible_task_digests(session, principal, selected)
    roots = {}
    for start in range(0, len(selected), MAX_CONCURRENT_MANIFEST_READS):
        batch = selected[start : start + MAX_CONCURRENT_MANIFEST_READS]
        roots.update(await _bulk_root_batch(storage, batch, digests, budget))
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
    base = await load_base(session, principal, benchmark_id, whole_repository=True)
    repo = await open_repo(session, base, github, principal)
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
        session,
        principal,
        benchmark_id,
        writable=True,
        refresh=True,
        whole_repository=True,
    )
    repo = await open_repo(session, base, github, principal, prepared=prepared)
    chosen = _checked_picks(repo.tree, picks)
    members = await listed_task_rows(session, base)
    budget = ManifestReadBudget()
    workspace = await synchronize_workspace(
        session,
        storage,
        principal,
        base,
        create=True,
        prepared=_PreparedWorkspaceSync(
            {folder: task_id for folder, task_id, _, _ in members}, budget
        ),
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
    await load_base(
        session, principal, benchmark_id, writable=True, whole_repository=True
    )
    await lock_source_import(session, benchmark_id)
    base = await load_base(
        session,
        principal,
        benchmark_id,
        writable=True,
        refresh=True,
        whole_repository=True,
    )
    workspace = await _workspace(session, base, create=False)
    if workspace is not None:
        if workspace.import_id != base.imported.import_id:
            raise WorkspaceRefused(
                "Repository import changed; reload before resetting picks"
            )
        workspace.picked_skills = None
        workspace.picked_files = None
        _forget_committed_overlay(workspace)


def _forget_committed_overlay(workspace: PromptWorkspace) -> None:
    """Drop the cached committed overlay, which was built from the previous picks."""
    workspace.committed_overlay_id = None
    workspace.committed_commit = None
    workspace.committed_members = None


def _mirror_targets(
    repo: RepoPrompts, at_head: dict[str, TreeEntry], paths: list[str]
) -> dict[str, str]:
    """Each mirrored copy of an edited skill file, mapped to its edit: its overlay path,
    for every skill baking it, in each `[prompts].mirrors` folder holding that skill."""
    if not repo.prompts.mirrors:
        return {}
    skills = list(repo.skills().values())
    holders = sorted(
        path
        for path, entry in at_head.items()
        if entry.kind == "tree"
        and any(_glob_matches(pattern, path) for pattern in repo.prompts.mirrors)
    )
    targets: dict[str, str] = {}
    for path in paths:
        for skill in (s for s in skills if path in s.baked):
            for holder in holders:
                if f"{holder}/{skill.name}/{SKILL_FILE}" in at_head:
                    targets[f"{holder}/{skill.baked[path]}"] = path
    return targets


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
    base = await _locked_base(session, principal, benchmark_id)
    repo = await open_repo(session, base, github, principal)
    workspace = await synchronize_workspace(session, storage, principal, base)
    edits = await _edited_files(session, workspace)
    drafts = await workspace_drafts(session, workspace)
    if workspace is None or not (edits or drafts):
        raise WorkspaceRefused("edit a prompt before opening a pull request")
    full_name, default = base.source.full_name, base.source.default_branch
    imported = {entry.path: entry.sha for entry in repo.tree}
    texts: dict[str, bytes | None] = {}
    for row in drafts:
        task = await session.get_one(Task, row.task_id)
        assert task.archive_digest is not None
        revision_id, changed = await task_draft_changes(
            session, storage, row.task_id, row.draft_id
        )
        prompt_text: str | None
        for path in changed:
            if not is_instruction_path(path):
                continue
            with authoring_refusals():
                await get_draft(session, principal, row.draft_id)
                revision = await session.get_one(DraftRevision, revision_id)
                try:
                    prompt_text = (
                        await read_draft_revision_file(storage, revision, path)
                    ).content
                except AuthoringNotFound:
                    prompt_text = None
            if prompt_text != await committed_instruction_text(storage, task, path):
                texts[f"{row.path}/{path}"] = (
                    prompt_text.encode() if prompt_text is not None else None
                )
    paths = sorted(edits) + list(texts)
    content: dict[str, str | None] = {
        path: _blob_sha(data) if data is not None else None
        for path, data in texts.items()
    }
    for path, edit in edits.items():
        content[path] = await _stored_blob_id(storage, edit.digest, edit.size_bytes)
    # The session stays open over the GitHub writes: a push is one owner's click, so
    # the pool is not at risk, and committing mid-push would split the pr_* update.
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
                chunks: AsyncIterator[bytes]
                if stored is not None:
                    chunks = stored_chunks(storage, stored.digest, stored.size_bytes)
                elif (text := texts[path]) is None:
                    files[path] = (None, modes.get(path, "100644"))
                    continue
                else:
                    chunks = _once(text)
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
                        f"Edited on {PRODUCT_NAME}:\n\n"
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
