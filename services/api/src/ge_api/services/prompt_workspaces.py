"""A repository benchmark's prompt workspace: the prompts its repository declares at
the imported commit, and the edits the owner keeps on the platform before committing."""

from __future__ import annotations

import hashlib
import tarfile
import zlib
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Callable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import aclosing, contextmanager, suppress
from dataclasses import dataclass, replace
from fnmatch import fnmatchcase
from functools import partial
from uuid import UUID

import httpx
import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api import prompt_listing_limits as listing_limits
from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    DraftRevision,
    PromptWorkspace,
    PromptWorkspaceDraft,
    PromptWorkspaceFile,
    PromptWorkspaceView,
    RepoBenchmark,
    RepoImport,
    RepoImportTask,
    RepoSource,
    SkillOverlay,
    Task,
    TaskDraft,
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
    PromptSkillRead,
    PromptTaskRead,
    PromptTreeEntry,
    PromptTreeRead,
    PromptViewRead,
    PromptViewWrite,
)
from ge_api.services.authoring import (
    MAX_FILE_BYTES,
    AuthoringError,
    AuthoringValidationError,
    create_or_resume_draft,
    read_bundle_text,
    read_draft_file,
    write_draft_file,
)
from ge_api.services.bundle_stream import UploadRefused
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkNotFound,
    load_owned,
    require_live,
)
from ge_api.services.repo_imports import name_import
from ge_api.services.repo_sources import (
    ManifestReport,
    SourceUnavailable,
    authorize_source_access,
    commit_tree,
    eval_sets,
    manifest_at,
)
from ge_api.services.skill_overlays import store_skill_overlay
from ge_api.services.task_tree import ManifestReadBudget, read_visible_task_manifests
from ge_core.bundle import SKILL_FILE, bundle_entries, is_instruction_path
from ge_core.github_app import (
    GithubApp,
    GithubBranchExists,
    GithubFileMissing,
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

#: The file every task folder keeps its instruction in.
INSTRUCTION_FILE = "instruction.md"


class WorkspaceNotFound(LookupError):
    """No benchmark of the caller's that a repository holds."""


class WorkspaceRefused(ValueError):
    """The workspace cannot act now: no import yet, access lost, an archived
    benchmark, or a task version that can no longer be edited."""


class WorkspaceInvalid(ValueError):
    """The request names a path or a change the workspace cannot take."""


@dataclass(frozen=True, slots=True)
class WorkspaceBase:
    """A repository benchmark and the import commit its workspace works against."""

    benchmark: CustomBenchmark
    link: RepoBenchmark
    source: RepoSource
    imported: RepoImport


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


async def load_base(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    *,
    writable: bool = False,
    refresh: bool = False,
) -> WorkspaceBase:
    """The caller's benchmark with its repository and imported commit; not found for
    anyone else's, and refused until imported (or archived, when *writable*)."""
    try:
        benchmark = await load_owned(session, principal, benchmark_id)
        if writable:
            require_live(benchmark)
    except CustomBenchmarkNotFound as exc:
        raise WorkspaceNotFound(str(exc)) from exc
    except CustomBenchmarkConflict as exc:
        raise WorkspaceRefused(str(exc)) from exc
    link = await session.get(RepoBenchmark, benchmark_id, populate_existing=refresh)
    if link is None:
        raise WorkspaceNotFound(f"benchmark {benchmark_id} is not kept on a repository")
    if link.import_id is None:
        raise WorkspaceRefused("import the repository before opening its prompts")
    imported = await session.get_one(
        RepoImport, link.import_id, populate_existing=refresh
    )
    source = await session.get_one(
        RepoSource, link.source_id, populate_existing=refresh
    )
    return WorkspaceBase(benchmark, link, source, imported)


@dataclass(frozen=True, slots=True)
class RepoReadInput:
    """Detached source and import inputs safe across a transaction boundary."""

    benchmark_id: UUID
    principal_id: str
    source: RepoSource
    import_id: UUID
    commit: str
    manifest_path: str | None


@dataclass(frozen=True, slots=True)
class RepoRead:
    """Authorized remote reports and trees, pending database revalidation."""

    prepared: RepoReadInput
    token: str
    full_name: str
    default_branch: str
    reports: tuple[ManifestReport, ...]


@dataclass(frozen=True, slots=True)
class PromptSourceIdentity:
    """The exact import and configured roots used for prompt discovery."""

    source_id: UUID
    import_id: UUID | None
    picked_skills: tuple[str, ...] | None
    picked_files: tuple[str, ...] | None


_SOURCE_FIELDS = (
    "source_id",
    "owner_id",
    "installation_id",
    "github_repo_id",
    "full_name",
    "default_branch",
    "github_user_id",
    "manifest_path",
)


def _repo_read_input(base: WorkspaceBase, principal_id: str) -> RepoReadInput:
    """Copy source values into an unattached row with no lazy database reads."""
    source = RepoSource(**{key: getattr(base.source, key) for key in _SOURCE_FIELDS})
    return RepoReadInput(
        base.benchmark.benchmark_id,
        principal_id,
        source,
        base.imported.import_id,
        base.imported.commit_sha,
        base.imported.manifest_path,
    )


async def prepare_repo_read(
    session: AsyncSession, principal: Principal, benchmark_id: UUID
) -> RepoReadInput:
    """Freeze authorized source inputs before the caller ends its read transaction."""
    return _repo_read_input(
        await load_base(session, principal, benchmark_id, refresh=True),
        principal.user_id,
    )


async def fetch_repo_read(prepared: RepoReadInput, github: GithubApp) -> RepoRead:
    """Fetch authorized GitHub reports under admission without opening a DB session."""
    with listing_limits.listing_slot(prepared.principal_id):
        return await _fetch_repo_read(prepared, github)


async def _fetch_repo_read(prepared: RepoReadInput, github: GithubApp) -> RepoRead:
    """Read source metadata and every needed tree without transaction ownership."""
    source = RepoSource(
        **{key: getattr(prepared.source, key) for key in _SOURCE_FIELDS}
    )
    try:
        token, repository = await authorize_source_access(source, github)
    except SourceUnavailable as exc:
        raise WorkspaceRefused(str(exc)) from exc
    source.full_name, source.default_branch = (
        repository.full_name,
        repository.default_branch,
    )
    reports = (
        [
            await manifest_at(
                source, github, token, prepared.commit, prepared.manifest_path
            )
        ]
        if prepared.manifest_path is not None
        else await eval_sets(source, github, token, prepared.commit)
    )
    loaded = []
    for report in reports:
        if report.commit is not None and report.status != "invalid":
            try:
                tree = await commit_tree(report, github, token, source.full_name)
            except (GithubFileMissing, ValueError) as exc:
                raise WorkspaceRefused(str(exc)) from exc
            report = replace(report, tree=tree)
        loaded.append(report)
    return RepoRead(
        prepared, token, source.full_name, source.default_branch, tuple(loaded)
    )


async def lock_source(session: AsyncSession, benchmark_id: UUID) -> None:
    """Serialize source choices before workspace and per-user view locks."""
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": f"prompt-source:{benchmark_id}"},
    )


async def read_prompt_source_identity(
    session: AsyncSession, benchmark_id: UUID
) -> PromptSourceIdentity | None:
    """Read current configured source values without ORM identity-map caching."""
    row = (
        await session.execute(
            sa.select(
                RepoBenchmark.source_id,
                RepoBenchmark.import_id,
                PromptWorkspace.picked_skills,
                PromptWorkspace.picked_files,
            )
            .outerjoin(
                PromptWorkspace,
                PromptWorkspace.benchmark_id == RepoBenchmark.benchmark_id,
            )
            .where(RepoBenchmark.benchmark_id == benchmark_id)
        )
    ).one_or_none()
    if row is None:
        return None
    chosen = _picked_prompts(row[2] or [], row[3] or []) if row[2] is not None else None
    return PromptSourceIdentity(
        row[0],
        row[1],
        tuple(chosen.skills) if chosen is not None else None,
        tuple(chosen.files) if chosen is not None else None,
    )


async def open_repo(
    session: AsyncSession,
    base: WorkspaceBase,
    github: GithubApp,
    *,
    prepared: RepoRead | None = None,
) -> RepoPrompts:
    """Bind authorized remote data to revalidated rows in the caller transaction."""
    read = prepared or await _fetch_repo_read(
        _repo_read_input(base, base.source.owner_id), github
    )
    expected = read.prepared
    if (
        expected.benchmark_id != base.benchmark.benchmark_id
        or expected.import_id != base.imported.import_id
        or expected.commit != base.imported.commit_sha
        or expected.manifest_path != base.imported.manifest_path
        or any(
            getattr(expected.source, key) != getattr(base.source, key)
            for key in _SOURCE_FIELDS
        )
    ):
        raise WorkspaceRefused(
            "Repository source or import changed; reload before continuing"
        )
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
        chosen = _picked_prompts(picks.picked_skills or [], picks.picked_files or [])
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
) -> PromptWorkspace | None:
    """The workspace with its task drafts moved onto the benchmark's current import."""
    workspace = await _workspace(session, base, create=create)
    if workspace is not None and workspace.import_id != base.imported.import_id:
        members = {
            folder: task_id for folder, task_id, _, _ in await _task_rows(session, base)
        }
        for row in await _draft_rows(session, workspace):
            await _rebase_draft(
                session, storage, principal, workspace, row, members.get(row.path)
            )
        workspace.import_id = base.imported.import_id
        await session.flush()
    return workspace


async def _rebase_draft(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    workspace: PromptWorkspace,
    row: PromptWorkspaceDraft,
    task_id: UUID | None,
) -> None:
    """Move one edited instruction onto *task_id*, its folder's version in the current
    import: the same text on a new draft, or dropped when the folder is gone."""
    if task_id == row.task_id:
        return
    with _authoring_refusals():
        old_task = await session.get_one(Task, row.task_id)
        assert old_task.archive_digest is not None
        changes = {}
        for entry in await bundle_entries(storage, old_task.archive_digest):
            if not entry.directory and is_instruction_path(entry.path):
                text = await instruction_text(
                    session,
                    storage,
                    principal,
                    workspace,
                    row.path,
                    row.task_id,
                    entry.path,
                )
                if text != await _base_text(storage, old_task, entry.path):
                    changes[entry.path] = text
        folder = row.path
        await session.delete(row)
        await session.flush()
        if task_id is not None:
            new_task = await session.get_one(Task, task_id)
            assert new_task.archive_digest is not None
            present = {
                entry.path
                for entry in await bundle_entries(storage, new_task.archive_digest)
                if not entry.directory
            }
            for path, text in changes.items():
                if path not in present:
                    continue
                await _set_instruction(
                    session, storage, principal, workspace, folder, task_id, path, text
                )


async def _draft_rows(
    session: AsyncSession, workspace: PromptWorkspace | None
) -> list[PromptWorkspaceDraft]:
    """The tasks whose instruction the workspace edited, by folder."""
    if workspace is None:
        return []
    rows = await session.scalars(
        sa.select(PromptWorkspaceDraft)
        .where(PromptWorkspaceDraft.workspace_id == workspace.workspace_id)
        .order_by(PromptWorkspaceDraft.path)
    )
    return list(rows)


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


async def _task_rows(
    session: AsyncSession, base: WorkspaceBase, *, limit: int | None = None
):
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
    *,
    base_entries: tuple[LayerEntry, ...] | None = None,
    budget: ManifestReadBudget | None = None,
) -> tuple[UUID, list[str]]:
    """A draft's current revision, and the files besides the instruction where its
    bundle differs from its task's."""
    draft = await session.get(TaskDraft, draft_id)
    task = await session.get(Task, task_id)
    assert draft is not None and task is not None and task.archive_digest is not None
    revision = await session.get(DraftRevision, draft.current_revision_id)
    assert revision is not None
    if base_entries is None:
        base_entries = await bundle_entries(storage, task.archive_digest)
    revised = (
        (await budget.read(storage, [revision.manifest_digest]))[
            revision.manifest_digest
        ]
        if budget is not None
        else await bundle_entries(storage, revision.manifest_digest)
    )
    before = {entry.path: entry for entry in base_entries}
    after = {entry.path: entry for entry in revised}
    # other_changes remains the public non-root file list; step prompts stay here.
    # QA applies is_instruction_path rather than changing that existing contract.
    changed = sorted(
        path
        for path in before.keys() | after.keys()
        if path != INSTRUCTION_FILE
        and before.get(path) != after.get(path)
        and not (before.get(path) or after[path]).directory
    )
    return revision.revision_id, changed


async def list_prompts(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    benchmark_id: UUID,
    github: GithubApp,
    *,
    prepared: RepoRead | None = None,
) -> PromptListingRead:
    """The prompts the benchmark's repository declares at its imported commit, grouped
    by skill folder and by task, each marked when the workspace edited it."""
    listing, _ = await discover_prompts(
        session, storage, principal, benchmark_id, github, prepared=prepared
    )
    return listing


async def discover_prompts(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    benchmark_id: UUID,
    github: GithubApp,
    *,
    prepared: RepoRead | None = None,
) -> tuple[PromptListingRead, PromptSourceIdentity]:
    """Keep discovered files and their locked source identity in one result."""
    with listing_limits.listing_slot(principal.user_id):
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
) -> tuple[PromptListingRead, PromptSourceIdentity]:
    """Collect a complete prompt selection under the caller's listing admission."""
    await lock_source(session, benchmark_id)
    base = await load_base(
        session, principal, benchmark_id, refresh=prepared is not None
    )
    repo = await open_repo(session, base, github, prepared=prepared)
    identity = PromptSourceIdentity(
        base.source.source_id,
        base.imported.import_id,
        tuple(repo.prompts.skills) if repo.picked else None,
        tuple(repo.prompts.files) if repo.picked else None,
    )
    workspace = await synchronize_workspace(session, storage, principal, base)
    edits = await _edited_files(session, workspace)
    drafts = {row.path: row for row in await _draft_rows(session, workspace)}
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
    task_rows = await _task_rows(
        session, base, limit=listing_limits.MAX_TASK_MANIFESTS + 1
    )
    budget = ManifestReadBudget()
    manifests = await read_visible_task_manifests(
        session, storage, principal, [row[1] for row in task_rows], budget=budget
    )
    tasks = [
        await _task_read(
            session,
            storage,
            folder,
            task_id,
            f"{org}/{name}",
            drafts,
            manifests[task_id],
            budget,
        )
        for folder, task_id, org, name in task_rows
    ]
    view = await read_view(session, principal, benchmark_id)
    view.open_paths = effective_prompt_paths(
        view,
        [
            file.path
            for skill in skills
            for file in skill.files
            if not file.changed_upstream
        ],
        [path for task in tasks for path in task.instruction_paths],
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
        ],
        tasks=tasks,
        view=view,
    )

    return listing, identity


def initial_prompt_paths(
    skill_paths: Sequence[str], instruction_paths: Sequence[str]
) -> list[str]:
    """Start with enabled skill entrypoints, or task instructions without skills."""
    return [
        path for path in skill_paths if path.rsplit("/", 1)[-1] == SKILL_FILE
    ] or list(instruction_paths)


def effective_prompt_paths(
    view: PromptViewRead, skill_paths: Sequence[str], instruction_paths: Sequence[str]
) -> list[str]:
    """Honor saved selections, including empty views, before shared defaults."""
    return (
        list(view.open_paths)
        if view.saved
        else initial_prompt_paths(skill_paths, instruction_paths)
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


async def _task_read(
    session: AsyncSession,
    storage: ObjectStorage,
    folder: str,
    task_id: UUID,
    name: str,
    drafts: dict[str, PromptWorkspaceDraft],
    entries: tuple[LayerEntry, ...],
    budget: ManifestReadBudget,
) -> PromptTaskRead:
    """One member's listing row, with its draft's revision and other changes."""
    row = drafts.get(folder)
    revision_id, other_changes = (
        await inspect_task_draft(
            session, storage, task_id, row.draft_id, base_entries=entries, budget=budget
        )
        if row is not None
        else (None, [])
    )
    instruction_paths = sorted(
        f"{folder}/{entry.path}"
        for entry in entries
        if not entry.directory and is_instruction_path(entry.path)
    )
    return PromptTaskRead(
        task_id=task_id,
        name=name,
        folder=folder,
        path=f"{folder}/{INSTRUCTION_FILE}",
        instruction_paths=instruction_paths,
        edited=row is not None,
        draft_id=row.draft_id if row is not None else None,
        revision_id=revision_id,
        other_changes=other_changes,
    )


async def _instruction_folder(
    session: AsyncSession, base: WorkspaceBase, path: str
) -> tuple[str, UUID, str] | None:
    """The folder and task id when *path* is an imported task's instruction file."""
    folder, _, name = path.rpartition("/")
    if name != INSTRUCTION_FILE:
        return None
    for found, task_id, _, _ in await _task_rows(session, base):
        relative = path.removeprefix(found + "/")
        if path.startswith(found + "/") and is_instruction_path(relative):
            return found, task_id, relative
    return None


async def _base_text(
    storage: ObjectStorage, task: Task, path: str = INSTRUCTION_FILE
) -> str:
    """A task version's committed instruction."""
    if task.archive_digest is None:
        raise WorkspaceRefused(f"task {task.task_id} has no stored bundle")
    with _authoring_refusals():
        return await read_bundle_text(storage, task.archive_digest, path)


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
    text: str,
) -> PromptWorkspaceDraft | None:
    """Make *text* the instruction of the task in *folder*: through its draft, which
    is made or resumed, and recorded as edited unless *text* is the committed one."""
    base_text = await _base_text(storage, await session.get_one(Task, task_id), path)
    row = await session.get(PromptWorkspaceDraft, (workspace.workspace_id, folder))
    if row is None and text == base_text:
        return None
    draft = await create_or_resume_draft(session, storage, principal, task_id)
    current = await read_draft_file(session, storage, principal, draft.draft_id, path)
    if current.content != text:
        await write_draft_file(
            session,
            storage,
            principal,
            draft.draft_id,
            path,
            text,
            expected_revision=current.revision_id,
        )
    revision_id, other_changes = await inspect_task_draft(
        session, storage, task_id, draft.draft_id
    )
    root_text = await read_draft_file(
        session, storage, principal, draft.draft_id, INSTRUCTION_FILE
    )
    unchanged = (
        root_text.content
        == await _base_text(storage, await session.get_one(Task, task_id))
        and not other_changes
    )
    if unchanged:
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


async def save_prompt_file(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    github: GithubApp,
    benchmark_id: UUID,
    path: str,
    data: bytes,
) -> PromptEditRead:
    """Keep *data* as the workspace's content of *path*: a task's instruction goes
    through its draft, any other declared prompt file to the content store."""
    _check_file_size(data)
    base = await load_base(session, principal, benchmark_id, writable=True)
    task = await _instruction_folder(session, base, path)
    if task is not None:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise WorkspaceInvalid(f"{path} is not UTF-8 text") from exc
        workspace = await synchronize_workspace(
            session, storage, principal, base, create=True
        )
        assert workspace is not None
        with _authoring_refusals():
            row = await _set_instruction(
                session, storage, principal, workspace, *task, text
            )
        return PromptEditRead(
            path=path,
            edited=row is not None,
            size=len(data),
            draft_id=row.draft_id if row else None,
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


async def discard_prompt_file(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    benchmark_id: UUID,
    path: str,
) -> None:
    """Return *path* to its committed content: an instruction's draft is written back
    to the committed text, and any other file's edit is dropped."""
    base = await load_base(session, principal, benchmark_id, writable=True)
    workspace = await synchronize_workspace(session, storage, principal, base)
    task = await _instruction_folder(session, base, path)
    if task is None:
        await _forget_file(session, workspace, path)
        return
    if workspace is not None:
        folder, task_id, path = task
        text = await _base_text(storage, await session.get_one(Task, task_id), path)
        with _authoring_refusals():
            await _set_instruction(
                session, storage, principal, workspace, folder, task_id, path, text
            )


async def _once(data: bytes) -> AsyncIterator[bytes]:
    """*data* as one chunk of a stream."""
    yield data


async def read_prompt_file(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    github: GithubApp,
    benchmark_id: UUID,
    path: str,
) -> AsyncIterator[bytes]:
    """The workspace's content of *path* as a stream: the edit when there is one, else
    the committed file, read from GitHub after the owner's access is confirmed."""
    base = await load_base(session, principal, benchmark_id)
    task = await _instruction_folder(session, base, path)
    if task is not None:
        workspace = await synchronize_workspace(session, storage, principal, base)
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
        task_id: folder for folder, task_id, _, _ in await _task_rows(session, base)
    }
    unknown = [str(t) for t in dict.fromkeys(edit.task_ids) if t not in members]
    if unknown:
        raise WorkspaceInvalid("not tasks of this benchmark: " + ", ".join(unknown))
    workspace = await synchronize_workspace(
        session, storage, principal, base, create=True
    )
    assert workspace is not None
    async with session.begin_nested():
        items = [
            await _edit_one(
                session, storage, principal, workspace, edit, members[task_id], task_id
            )
            for task_id in dict.fromkeys(edit.task_ids)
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


def _picked_prompts(skills: list[str], files: list[str]) -> Prompts:
    """Picks as prompts, a picked `SKILL.md` standing for its skill folder so its edits
    run rather than only reaching the pull request."""
    folders = [
        path.rpartition("/")[0] for path in files if path.endswith(f"/{SKILL_FILE}")
    ]
    return Prompts(
        skills=list(dict.fromkeys([*skills, *folders])),
        files=[path for path in files if not path.endswith(f"/{SKILL_FILE}")],
    )


def _checked_picks(tree: list[TreeEntry], picks: PromptPicks) -> Prompts:
    """*picks* as prompts, once each skill names a folder and each file a file (or a
    glob matching one) of *tree*; `WorkspaceInvalid` names the first that does not."""
    try:
        chosen = _picked_prompts(picks.skills, picks.files)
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
) -> None:
    """Store the owner's picked prompts in place of the manifest's `[prompts]`."""
    await lock_source(session, benchmark_id)
    base = await load_base(session, principal, benchmark_id, writable=True)
    repo = await open_repo(session, base, github)
    chosen = _checked_picks(repo.tree, picks)
    workspace = await synchronize_workspace(
        session, storage, principal, base, create=True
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
    drafts = await _draft_rows(session, workspace)
    if workspace is None or not (edits or drafts):
        raise WorkspaceRefused("edit a prompt before opening a pull request")
    full_name, default = base.source.full_name, base.source.default_branch
    imported = {entry.path: entry.sha for entry in repo.tree}
    texts: dict[str, bytes] = {}
    for row in drafts:
        task = await session.get_one(Task, row.task_id)
        assert task.archive_digest is not None
        for bundle_entry in await bundle_entries(storage, task.archive_digest):
            if not bundle_entry.directory and is_instruction_path(bundle_entry.path):
                prompt_text = await instruction_text(
                    session,
                    storage,
                    principal,
                    workspace,
                    row.path,
                    row.task_id,
                    bundle_entry.path,
                )
                if prompt_text != await _base_text(storage, task, bundle_entry.path):
                    texts[f"{row.path}/{bundle_entry.path}"] = prompt_text.encode()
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
