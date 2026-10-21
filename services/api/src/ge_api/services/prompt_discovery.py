"""Detached repository discovery and locked prompt-source identity checks."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, replace
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api import prompt_listing_limits as listing_limits
from ge_api.db.tables import (
    CustomBenchmark,
    PromptWorkspace,
    RepoBenchmark,
    RepoImport,
    RepoSource,
)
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
from ge_core.bundle import SKILL_FILE
from ge_core.github_app import GithubApp, GithubFileMissing
from ge_core.ports.identity import Principal
from ge_core.repo_manifest import Prompts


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
    # Detached picks retain no benchmark row; clean ORM identities are weakly held.
    # The request reloads liveness after GitHub, even with expire_on_commit=False.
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
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    *,
    writable: bool = False,
) -> RepoReadInput:
    """Freeze authorized source inputs before the caller ends its read transaction."""
    return _repo_read_input(
        await load_base(
            session, principal, benchmark_id, writable=writable, refresh=True
        ),
        principal.user_id,
    )


async def fetch_repo_read(
    prepared: RepoReadInput, github: GithubApp, *, admitted: bool = False
) -> RepoRead:
    """Fetch authorized GitHub reports under admission without opening a DB session."""
    with (
        nullcontext()
        if admitted
        else listing_limits.listing_slot(prepared.principal_id)
    ):
        return await _fetch_repo_read(prepared, github)


async def read_repo(
    base: WorkspaceBase,
    github: GithubApp,
    principal: Principal,
    *,
    admitted: bool = False,
) -> RepoRead:
    """Read the owner's repository under the caller's shared discovery admission."""
    return await fetch_repo_read(
        _repo_read_input(base, principal.user_id), github, admitted=admitted
    )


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


def prompts_from_picks(skills: list[str], files: list[str]) -> Prompts:
    """Convert picks to prompts, with a picked `SKILL.md` denoting its skill folder."""
    folders = [
        path.rpartition("/")[0] for path in files if path.endswith(f"/{SKILL_FILE}")
    ]
    return Prompts(
        skills=list(dict.fromkeys([*skills, *folders])),
        files=[path for path in files if not path.endswith(f"/{SKILL_FILE}")],
    )


async def lock_source_import(session: AsyncSession, benchmark_id: UUID) -> None:
    """Lock source before link, matching import completion and rename writes."""
    await session.execute(
        sa.select(RepoSource.source_id)
        .join(RepoBenchmark, RepoBenchmark.source_id == RepoSource.source_id)
        .where(RepoBenchmark.benchmark_id == benchmark_id)
        .with_for_update(of=RepoSource)
    )
    await session.execute(
        sa.select(RepoBenchmark.benchmark_id)
        .where(RepoBenchmark.benchmark_id == benchmark_id)
        .with_for_update(read=True)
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
