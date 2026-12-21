"""Detached repository discovery and locked prompt-source identity checks."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CustomBenchmark,
    PromptWorkspace,
    RepoBenchmark,
    RepoImport,
    RepoImportTree,
    RepoSource,
)
from ge_api.services.benchmark_access import benchmark_grant, edit_grant_applies
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkNotFound,
    load_owned,
    require_live,
)
from ge_api.services.repo_sources import (
    ManifestReport,
    SourceUnavailable,
    authorize_source_access,
    commit_tree,
    eval_sets,
    manifest_at,
)
from ge_cli_core.repo_manifest import Prompts, RepoManifest
from ge_core.bundle import SKILL_FILE
from ge_core.github_app import GithubApp, GithubFileMissing, TreeEntry
from ge_core.ports.identity import Principal


class WorkspaceNotFound(LookupError):
    """No benchmark of the caller's that a repository holds."""


class WorkspaceRefused(ValueError):
    """The workspace cannot act now: no import yet, access lost, an archived
    benchmark, or a task version that can no longer be edited."""


#: The 413 detail for a prompt past the 2 MiB file cap, on every read and save.
PROMPT_TOO_LARGE = "Prompt exceeds 2 MiB"


class BlobTooLarge(WorkspaceRefused):
    """GitHub sent more bytes for a blob than a prompt file may hold."""


class WorkspaceInvalid(ValueError):
    """The request names a path or a change the workspace cannot take."""


@dataclass(frozen=True, slots=True)
class WorkspaceBase:
    """A repository benchmark and the import commit its workspace works against."""

    benchmark: CustomBenchmark
    link: RepoBenchmark
    source: RepoSource
    imported: RepoImport
    #: False for a share that cannot edit, which reads committed prompts and no drafts.
    can_edit: bool = True


async def load_base(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    *,
    writable: bool = False,
    refresh: bool = False,
    whole_repository: bool = False,
) -> WorkspaceBase:
    """The benchmark with its repository and import, for a caller who may read it, edit
    it when *writable*, or own it for *whole_repository*; refused until imported."""
    # Detached picks retain no benchmark row; clean ORM identities are weakly held.
    # The request reloads liveness after GitHub, even with expire_on_commit=False.
    try:
        # A share or a publish reaches the benchmark's prompts, never the rest of the
        # repository; picks count, and only the owner or an admin sets them. Neither
        # asks new consent, by the principal's call: the share dialog says so, and a
        # publish gives readers what the owner can view.
        edit = None if whole_repository else writable
        benchmark = await load_owned(session, principal, benchmark_id, edit=edit)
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
    can_edit = (
        writable
        or principal.is_admin
        or benchmark.owner_id == principal.user_id
        or (
            edit_grant_applies(principal, benchmark)
            and bool(
                await session.scalar(
                    sa.select(benchmark_grant(principal, benchmark_id, edit=True))
                )
            )
        )
    )
    return WorkspaceBase(benchmark, link, source, imported, can_edit)


@dataclass(frozen=True, slots=True)
class RepoReadInput:
    """Detached source and import inputs safe across a transaction boundary."""

    benchmark_id: UUID
    principal_id: str
    source: RepoSource
    import_id: UUID
    commit: str
    manifest_path: str | None
    #: The import's stored tree and parsed manifest, when an earlier read kept them.
    tree: tuple[TreeEntry, ...] | None = None
    manifest: RepoManifest | None = None
    #: The owner's picked skill roots, which replace `[prompts].skills` when set.
    picked_skills: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RepoRead:
    """Authorized reports and trees, from GitHub or the import's kept tree, pending
    database revalidation."""

    prepared: RepoReadInput
    token: str
    full_name: str
    default_branch: str
    reports: tuple[ManifestReport, ...]
    #: Each `plugin.toml` at or above a declared or picked skill root, by path, as text.
    plugins: Mapping[str, str] = field(default_factory=dict)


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


async def _repo_read_input(
    session: AsyncSession, base: WorkspaceBase, principal_id: str
) -> RepoReadInput:
    """Copy source values, and the import's kept tree, into unattached inputs."""
    kept = await session.get(RepoImportTree, base.imported.import_id)
    picked = await session.scalar(
        sa.select(PromptWorkspace.picked_skills).where(
            PromptWorkspace.benchmark_id == base.benchmark.benchmark_id,
            PromptWorkspace.picked_skills.is_not(None),
        )
    )
    source = RepoSource(**{key: getattr(base.source, key) for key in _SOURCE_FIELDS})
    return RepoReadInput(
        base.benchmark.benchmark_id,
        principal_id,
        source,
        base.imported.import_id,
        base.imported.commit_sha,
        base.imported.manifest_path,
        # Review note: loading and building an 8,812-entry kept tree measured 13 ms
        # median against a 1.6-2 s read (mostly the GitHub access check), so each read
        # builds it rather than keep a parsed tree in process or split it into rows.
        tuple(TreeEntry(**row) for row in kept.tree) if kept and kept.tree else None,
        RepoManifest.model_validate(kept.manifest) if kept else None,
        tuple(picked or ()),
    )


async def keep_import_tree(
    session: AsyncSession, read: RepoRead, manifest_path: str | None
) -> None:
    """Keep the tree and manifest a GitHub read found at *manifest_path* for its import;
    its commit never moves, and a concurrent first read's row wins."""
    prepared = read.prepared
    # Review note: a kept row cannot go stale. An import's commit is set only when
    # its row is created and its manifest_path only while unnamed (name_import), and
    # a row is kept only once both match the report, so readers need no recheck.
    if manifest_path is None or prepared.tree is not None:
        return
    report = next(
        (
            report
            for report in read.reports
            if report.status == "found"
            and report.commit == prepared.commit
            and report.path == manifest_path
        ),
        None,
    )
    if report is None or report.tree is None or report.manifest is None:
        return
    statement = pg_insert(RepoImportTree).values(
        import_id=prepared.import_id,
        tree=[asdict(entry) for entry in report.tree],
        manifest=report.manifest.model_dump(mode="json", by_alias=True),
    )
    # A package import already pinned its mapping. Only a prompt read needs the tree.
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=[RepoImportTree.import_id],
            set_={"tree": statement.excluded.tree},
            where=RepoImportTree.tree == [],
        )
    )


async def prepare_repo_read(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    *,
    writable: bool = False,
    whole_repository: bool = False,
) -> RepoReadInput:
    """Freeze authorized source inputs before the caller ends its read transaction."""
    return await _repo_read_input(
        session,
        await load_base(
            session,
            principal,
            benchmark_id,
            writable=writable,
            refresh=True,
            whole_repository=whole_repository,
        ),
        principal.user_id,
    )


async def read_repo(
    session: AsyncSession,
    base: WorkspaceBase,
    github: GithubApp,
    principal: Principal,
) -> RepoRead:
    """Read the owner's repository from GitHub, or from its kept tree."""
    prepared = await _repo_read_input(session, base, principal.user_id)
    return await fetch_repo_read(prepared, github)


async def fetch_repo_read(prepared: RepoReadInput, github: GithubApp) -> RepoRead:
    """Read source metadata and every needed tree without a DB session."""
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
    if prepared.manifest_path is not None and prepared.tree is not None:
        assert prepared.manifest is not None
        kept = ManifestReport(
            "found",
            prepared.commit,
            manifest=prepared.manifest,
            path=prepared.manifest_path,
            tree=list(prepared.tree),
        )
        return RepoRead(
            prepared,
            token,
            source.full_name,
            source.default_branch,
            (kept,),
            await _plugin_manifests(
                (kept,), github, token, source.full_name, picked=prepared.picked_skills
            ),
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
        prepared,
        token,
        source.full_name,
        source.default_branch,
        tuple(loaded),
        await _plugin_manifests(
            loaded, github, token, source.full_name, picked=prepared.picked_skills
        ),
    )


async def _plugin_manifests(
    reports: Sequence[ManifestReport],
    github: GithubApp,
    token: str,
    full_name: str,
    *,
    picked: Sequence[str] = (),
) -> dict[str, str]:
    """The `plugin.toml` in each folder at or above a declared or picked skill root, as
    text; the read cannot know which list `open_repo` applies, so it covers both."""
    from ge_api.services.repo_blobs import fetch_verified_blob  # it imports this module

    # Review (PR 1447, manifests of every eval set in one map) does not hold: each tree
    # is the whole repository at the read's one commit, so a path is the same blob in
    # every report, and `RepoPrompts` reads only the manifests above its own skills.
    found: dict[str, str] = {}
    for report in reports:
        if report.tree is None:
            continue
        declared = report.manifest.prompts.skills if report.manifest else []
        blobs = {e.path: e for e in report.tree if e.kind == "blob"}
        # Review (PR 1447, child skills' manifests unread) does not hold: `skill_files`
        # finds skills at a root or its direct children, and `_plugin_skill` reads only
        # above a skill's folder, so every manifest it reads is at or above the root.
        for path in plugin_manifest_paths([*declared, *picked]):
            if path in blobs and path not in found:
                data = await fetch_verified_blob(
                    github, token, full_name, blobs[path].sha
                )
                found[path] = data.decode(errors="replace")
    return found


def plugin_manifest_paths(roots: Sequence[str]) -> list[str]:
    """Each `plugin.toml` path at or above a skill root, where `RepoPrompts` looks for
    the skill's plugin."""
    paths: dict[str, None] = {}
    for root in roots:
        parts = root.split("/")
        for end in range(len(parts) + 1):
            paths["/".join([*parts[:end], "plugin.toml"])] = None
    return list(paths)


def refuse_unread_manifests(
    tree: Sequence[TreeEntry], roots: Sequence[str], plugins: Mapping[str, str]
) -> None:
    """Refuse a read whose manifests were fetched for picks the owner has since changed,
    so a newly picked plugin skill is never laid out as a plain folder."""
    blobs = {e.path for e in tree if e.kind == "blob"}
    if any(p in blobs and p not in plugins for p in plugin_manifest_paths(roots)):
        raise WorkspaceRefused("Prompt picks changed; reload before continuing")


async def lock_source(
    session: AsyncSession, benchmark_id: UUID, *, shared: bool = False
) -> None:
    """Serialize source choices before workspace and per-user view locks; *shared*
    readers run together and wait only for a writer."""
    lock = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
    await session.execute(
        sa.text(f"SELECT {lock}(hashtextextended(:scope, 0))"),
        {"scope": f"prompt-source:{benchmark_id}"},
    )


def prompts_from_picks(skills: list[str], files: list[str]) -> Prompts:
    """Convert picks to prompts, with a picked `SKILL.md` denoting its skill folder."""
    folders = [
        path.rpartition("/")[0] for path in files if path.endswith(f"/{SKILL_FILE}")
    ]
    return Prompts(
        skills=list(dict.fromkeys([*skills, *folders])),
        files=[path for path in files if not path.endswith(f"/{SKILL_FILE}")],
    )


async def lock_source_import(
    session: AsyncSession, benchmark_id: UUID, *, shared: bool = False
) -> None:
    """Lock source before link, matching import completion and rename writes; *shared*
    readers take key-share locks, so a rename a reader writes waits, not deadlocks."""
    await session.execute(
        sa.select(RepoSource.source_id)
        .join(RepoBenchmark, RepoBenchmark.source_id == RepoSource.source_id)
        .where(RepoBenchmark.benchmark_id == benchmark_id)
        .with_for_update(of=RepoSource, read=shared, key_share=shared)
    )
    await session.execute(
        sa.select(RepoBenchmark.benchmark_id)
        .where(RepoBenchmark.benchmark_id == benchmark_id)
        .with_for_update(read=True, key_share=shared)
    )


def revalidate_repo_read(base: WorkspaceBase, read: RepoRead) -> None:
    """Refuse remote data fetched against source or import values that changed."""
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
    chosen = (
        prompts_from_picks(row[2] or [], row[3] or []) if row[2] is not None else None
    )
    return PromptSourceIdentity(
        row[0],
        row[1],
        tuple(chosen.skills) if chosen is not None else None,
        tuple(chosen.files) if chosen is not None else None,
    )
