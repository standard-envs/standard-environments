"""Repositories users connect through the platform's GitHub App, and their manifests."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import PurePosixPath
from typing import Any, Literal, NamedTuple, cast
from uuid import UUID

import httpx
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from ge_api.db.tables import (
    GithubInstallationGrant,
    RepoBenchmark,
    RepoSource,
    WorkflowLaneRepository,
    WorkflowRepository,
)
from ge_api.services.live_changes import notify_trace_folder
from ge_api.settings import ApiSettings
from ge_cli_core.repo_manifest import (
    DEFAULT_MANIFEST_PATH,
    DEFAULT_TASKS_ROOT,
    MANIFEST_NAMES,
    MAX_MANIFEST_BYTES,
    ManifestInvalid,
    RepoManifest,
    WorkflowManifest,
    canonical_manifest_path,
    manifest_candidates,
    nameable_manifest_path,
    parse_manifest,
)

# Review note (PR 797): no port here, like credentials.py; the concrete client is
# injected per request through `deps.Github`, which tests replace.
from ge_core.github_app import (
    Connection,
    GithubApp,
    GithubAppConfig,
    GithubFileMissing,
    GithubInstallationGone,
    GithubRepositoryUnavailable,
    Repository,
    TreeEntry,
    WriteToken,
)
from ge_core.ports.identity import Principal

__all__ = [
    "Connected",
    "ManifestReport",
    "SourceUnavailable",
    "RepoSourceNotFound",
    "RepoSourceRefused",
    "add_repo_source",
    "authorize_source",
    "authorize_source_access",
    "authorize_source_write",
    "connect_github",
    "default_branch_tree",
    "delete_repo_source",
    "github_rate_limited",
    "github_wait",
    "list_repo_sources",
    "load_own_repo_source",
    "load_repo_source",
    "lock_authorized_source",
    "commit_tree",
    "eval_sets",
    "manifest_at",
    "read_sets",
]


#: How long a grant can add repositories; access GitHub listed may since be revoked.
GRANT_LIFETIME = timedelta(hours=1)


def github_rate_limited(response: httpx.Response) -> bool:
    """Recognize primary and secondary GitHub rate limits."""
    return response.status_code == 429 or (
        response.status_code == 403
        and (
            response.headers.get("x-ratelimit-remaining") == "0"
            or "retry-after" in response.headers
        )
    )


def github_wait(headers: httpx.Headers) -> timedelta | None:
    """Use GitHub's retry delay or, for exhausted primary quotas, the reset time."""
    after = headers.get("retry-after", "")
    reset = headers.get("x-ratelimit-reset", "")
    try:
        if after.isdecimal():
            return timedelta(seconds=int(after))
        if headers.get("x-ratelimit-remaining") == "0" and reset.isdecimal():
            return timedelta(seconds=max(int(reset) - time.time(), 1))
    except (ValueError, OverflowError):
        return None
    return None


class RepoSourceNotFound(LookupError):
    """No source by that id that the caller may read."""


class RepoSourceRefused(ValueError):
    """The caller has not proven access to that installation or repository."""


@dataclass(frozen=True, slots=True)
class Connected:
    """A connect's listing, and the repository ids the caller's previous grant for their
    installation did not list (every one, for an installation granted the first time).
    """

    connection: Connection
    added: frozenset[int]


async def connect_github(
    session: AsyncSession, principal: Principal, github: GithubApp, *, code: str
) -> Connected:
    """Record a grant for every installation of the App the caller may use, with the
    repositories they reach there; a reconnect replaces earlier grants."""
    connection = await github.user_installations(code)
    found = connection.installations
    previous = dict(
        (
            await session.execute(
                sa.select(
                    GithubInstallationGrant.installation_id,
                    GithubInstallationGrant.repository_ids,
                ).where(GithubInstallationGrant.user_id == principal.user_id)
            )
        )
        .tuples()
        .all()
    )
    added = frozenset(
        repo.github_repo_id
        for installation, repositories in found
        for repo in repositories
        if repo.github_repo_id not in previous.get(installation.installation_id, ())
    )
    # GitHub no longer lists the rest for this user, so their grants go.
    await session.execute(
        sa.delete(GithubInstallationGrant).where(
            GithubInstallationGrant.user_id == principal.user_id,
            GithubInstallationGrant.installation_id.not_in(
                [installation.installation_id for installation, _ in found]
            ),
        )
    )
    for installation, repositories in found:
        values = {
            "user_id": principal.user_id,
            "installation_id": installation.installation_id,
            "account_login": installation.account_login,
            "account_type": installation.account_type,
            "github_user_id": connection.user_id,
            "repository_ids": [repo.github_repo_id for repo in repositories],
            "verified_at": sa.func.now(),
        }
        statement = insert(GithubInstallationGrant).values(values)
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=["user_id", "installation_id"],
                set_={
                    key: statement.excluded[key] for key in values if key != "user_id"
                },
            )
        )
    return Connected(connection=connection, added=added)


async def add_repo_source(
    session: AsyncSession,
    principal: Principal,
    github: GithubApp,
    *,
    installation_id: int,
    github_repo_id: int,
    manifest_path: str | None,
) -> RepoSource:
    """Record, or refresh, a repository the caller's grant reaches, read from GitHub by
    id so a reinstall or rename updates the existing row."""
    grant = await session.scalar(
        sa.select(GithubInstallationGrant).where(
            GithubInstallationGrant.user_id == principal.user_id,
            GithubInstallationGrant.installation_id == installation_id,
            GithubInstallationGrant.verified_at > sa.func.now() - GRANT_LIFETIME,
        )
    )
    if grant is None or github_repo_id not in grant.repository_ids:
        raise RepoSourceRefused(
            "connect GitHub again: that repository is not one you reach there"
        )
    try:
        token = await github.installation_token(installation_id, github_repo_id)
    except GithubRepositoryUnavailable as exc:
        raise RepoSourceRefused(f"connect GitHub again: {exc}") from exc
    repository = await github.repository(token, github_repo_id)
    # The grant may be up to an hour old; GitHub's answer now decides, as on every read.
    if not await github.can_read(token, repository.full_name, grant.github_user_id):
        raise RepoSourceRefused(
            "connect GitHub again: you no longer have access to that repository"
        )
    values = {
        "owner_id": principal.user_id,
        "installation_id": installation_id,
        "github_repo_id": github_repo_id,
        "full_name": repository.full_name,
        "default_branch": repository.default_branch,
        "github_user_id": grant.github_user_id,
        "manifest_path": manifest_path or DEFAULT_MANIFEST_PATH,
    }
    # A re-add that names no path keeps the stored one.
    refreshed = ["installation_id", "full_name", "default_branch", "github_user_id"]
    if manifest_path is not None:
        refreshed.append("manifest_path")
    earlier = (
        await session.execute(
            sa.select(RepoSource.manifest_path, RepoSource.default_branch).where(
                RepoSource.owner_id == principal.user_id,
                RepoSource.github_repo_id == github_repo_id,
            )
        )
    ).first()
    earlier_path, earlier_branch = earlier if earlier else (None, None)
    statement = insert(RepoSource).values(values)
    source_id = await session.scalar(
        statement.on_conflict_do_update(
            index_elements=["owner_id", "github_repo_id"],
            set_={key: statement.excluded[key] for key in refreshed},
        ).returning(RepoSource.source_id)
    )
    row = await session.get(RepoSource, source_id, populate_existing=True)
    assert row is not None
    _invalidate_moved_snapshot(row, earlier_path, earlier_branch)
    if earlier_path is not None and earlier_path != row.manifest_path:
        await _move_link(session, row.source_id, earlier_path, row.manifest_path)
    return row


def _invalidate_moved_snapshot(
    row: RepoSource, earlier_path: str | None, earlier_branch: str | None
) -> None:
    """A re-add that moved the path or branch leaves no snapshot for the old read."""
    if (earlier_path is not None and earlier_path != row.manifest_path) or (
        earlier_branch is not None and earlier_branch != row.default_branch
    ):
        row.snapshot = None
        row.snapshot_stale_at = datetime.now(UTC)


async def _move_link(
    session: AsyncSession, source_id: UUID, earlier: str, path: str
) -> None:
    """Move the benchmark the source's old path kept to its new path, unless a
    benchmark already keeps the new one."""
    taken = await session.scalar(
        sa.select(RepoBenchmark.benchmark_id).where(
            RepoBenchmark.source_id == source_id, RepoBenchmark.manifest_path == path
        )
    )
    if taken is None:
        await session.execute(
            sa.update(RepoBenchmark)
            .where(
                RepoBenchmark.source_id == source_id,
                RepoBenchmark.manifest_path == earlier,
            )
            .values(manifest_path=path)
        )


async def load_repo_source(
    session: AsyncSession, principal: Principal, source_id: UUID
) -> RepoSource:
    """The source if the caller owns it or is an admin; anyone else gets not found."""
    query = (
        sa.select(RepoSource)
        .where(RepoSource.source_id == source_id)
        .options(undefer(RepoSource.snapshot))
    )
    if not principal.is_admin:
        query = query.where(RepoSource.owner_id == principal.user_id)
    row = await session.scalar(query)
    if row is None:
        raise RepoSourceNotFound(f"no repository source {source_id}")
    return row


async def load_own_repo_source(
    session: AsyncSession, principal: Principal, source_id: UUID, *, lock: bool = False
) -> RepoSource:
    """The source to its owner alone, since GitHub is read with the owner's access;
    *lock* keeps it from being removed until this transaction ends."""
    query = sa.select(RepoSource).where(
        RepoSource.source_id == source_id, RepoSource.owner_id == principal.user_id
    )
    if lock:
        query = query.with_for_update(read=True, key_share=True)
    row = await session.scalar(query)
    if row is None:
        raise RepoSourceNotFound(f"no repository source {source_id}")
    return row


async def list_repo_sources(
    session: AsyncSession,
    principal: Principal,
    *,
    full_name: str | None = None,
) -> list[RepoSource]:
    """All the caller's sources, newest first, only those named *full_name* (GitHub
    names ignore case) when it is given; no cap, since none had a recorded incident."""
    query = sa.select(RepoSource).where(RepoSource.owner_id == principal.user_id)
    # Review note (#1690 review): `ix_repo_sources_owner_created` serves the owner
    # filter, and the `full_name_shape` CHECK keeps stored names ASCII, where `lower`
    # and `casefold` agree.
    if full_name is not None:
        query = query.where(
            sa.func.lower(RepoSource.full_name) == sa.func.lower(full_name)
        )
    return list(
        await session.scalars(
            query.order_by(RepoSource.created_at.desc(), RepoSource.source_id.desc())
        )
    )


async def delete_repo_source(
    session: AsyncSession, principal: Principal, source_id: UUID
) -> None:
    """Forget a source and the workflow links to it; the App installation on GitHub is
    the user's to remove."""
    source = await load_repo_source(session, principal, source_id)
    # Locked before its links are read: a link being made at this moment is either read
    # here, or finds no source.
    locked = await session.scalar(
        sa.select(RepoSource.source_id)
        .where(RepoSource.source_id == source_id)
        .with_for_update()
    )
    if locked is None:
        raise RepoSourceNotFound(f"no repository source {source_id}")
    linked = sa.union(
        sa.select(WorkflowRepository.workflow_id).where(
            WorkflowRepository.source_id == source_id
        ),
        sa.select(WorkflowLaneRepository.workflow_id).where(
            WorkflowLaneRepository.source_id == source_id
        ),
    )
    for workflow_id in sorted(await session.scalars(linked)):
        await notify_trace_folder(session, workflow_id)
    await session.delete(source)


@dataclass(frozen=True, slots=True)
class ManifestReport:
    """What the manifest at a commit says, or why it cannot be read."""

    status: Literal["found", "missing", "invalid", "disconnected", "no-access"]
    commit: str | None = None
    reason: str | None = None
    manifest: RepoManifest | None = None
    #: The eval set's key, its manifest's path whether or not that file exists; None
    #: when the repository itself could not be read.
    path: str | None = None
    #: The commit's tree when discovery listed it, so an import does not list it again.
    tree: list[TreeEntry] | None = None
    manifest_digest: str | None = None
    #: The tasks folder, kept when only metadata is read and the manifest is dropped.
    tasks_root_path: str | None = None

    def tasks_root(self) -> str:
        """The declared collection or generator output, defaulting to `evals`."""
        if self.tasks_root_path is not None:
            return self.tasks_root_path
        return self.manifest.tasks_root if self.manifest else DEFAULT_TASKS_ROOT


class Headline(NamedTuple):
    """The report that headlines a read, and the reason the read repeats."""

    report: ManifestReport
    reason: str | None


class SourceUnavailable(RuntimeError):
    """The App is gone from the repository, or its owner may no longer read it;
    `status` is the `ManifestReport` status that says so."""

    def __init__(self, status: Literal["disconnected", "no-access"], reason: str):
        """Carry *status* beside the *reason* shown to the user."""
        super().__init__(reason)
        self.status = status


async def authorize_source_access(
    source: RepoSource, github: GithubApp
) -> tuple[str, Repository]:
    """Authorize the repository owner through GitHub without database access."""
    try:
        token = await github.installation_token(
            source.installation_id, source.github_repo_id
        )
    except (GithubInstallationGone, GithubRepositoryUnavailable) as exc:
        raise SourceUnavailable("disconnected", str(exc)) from exc
    repository = await github.repository(token, source.github_repo_id)
    # Removed from the repository or org on GitHub: nothing from there is read, and a
    # rename since is neither stored nor named back.
    if not await github.can_read(token, repository.full_name, source.github_user_id):
        raise SourceUnavailable(
            "no-access",
            f"the owner no longer has access to {source.full_name} on GitHub",
        )
    return token, repository


async def authorize_source_write(
    source: RepoSource, github: GithubApp
) -> tuple[WriteToken, Repository]:
    """The App's write token for *source*, minted only once GitHub says its owner may
    push there now; `GithubPermissionsNotApproved` reaches the caller with its link."""
    token, repository = await authorize_source_access(source, github)
    # The App writes as itself, so GitHub no longer checks the person behind it.
    if not await github.can_write(token, repository.full_name, source.github_user_id):
        raise SourceUnavailable(
            "no-access",
            f"the owner may not push to {source.full_name} on GitHub",
        )
    try:
        write = await github.write_token(source.installation_id, source.github_repo_id)
    except (GithubInstallationGone, GithubRepositoryUnavailable) as exc:
        raise SourceUnavailable("disconnected", str(exc)) from exc
    return write, repository


async def lock_authorized_source(
    session: AsyncSession, source: RepoSource, repository: Repository | None
) -> RepoSource | None:
    """Lock a surviving source and apply the authorized rename unless another
    writer already changed its name or default branch."""
    # populate_existing can refresh the very same instance in place.
    loaded = (source.full_name, source.default_branch)
    # Without `read`, SQLAlchemy's `key_share` takes FOR NO KEY UPDATE on PostgreSQL.
    locked = await session.get(
        RepoSource,
        source.source_id,
        with_for_update={"key_share": True},
        populate_existing=True,
    )
    if (
        locked is not None
        and repository is not None
        and (locked.full_name, locked.default_branch) == loaded
    ):
        locked.full_name = repository.full_name
        locked.default_branch = repository.default_branch
    return locked


async def authorize_source(
    session: AsyncSession, source: RepoSource, github: GithubApp
) -> str:
    """Authorize source access and persist an authorized rename in this transaction."""
    token, repository = await authorize_source_access(source, github)
    if (repository.full_name, repository.default_branch) != (
        source.full_name,
        source.default_branch,
    ):
        source_id = source.source_id
        if await lock_authorized_source(session, source, repository) is None:
            raise RepoSourceNotFound(f"no repository source {source_id}")
        await session.flush()
    return token


async def default_branch_tree(
    session: AsyncSession, source: RepoSource, github: GithubApp
) -> tuple[str, list[TreeEntry] | None]:
    """The default branch's newest commit, and its tree unless GitHub truncates it."""
    token = await authorize_source(session, source, github)
    commit = await github.head_commit(token, source.full_name, source.default_branch)
    try:
        return commit, await github.tree(token, source.full_name, commit)
    except ValueError:
        return commit, None


async def _tree_or_none(
    github: GithubApp, token: str, full_name: str, commit: str
) -> list[TreeEntry] | None:
    """The tree at *commit*, or None when GitHub truncates it (an import refuses that
    tree anyway)."""
    # Review note (PR 893): one tree read per manifest read, the same read every import
    # makes; no cache (in-memory caches are banned) and the session hold is PR 797's
    # accepted trade. Flooding it takes an invited user's own repository.
    try:
        return await github.tree(token, full_name, commit)
    except (GithubFileMissing, ValueError):
        return None


async def _read_set(
    source: RepoSource,
    github: GithubApp,
    token: str,
    commit: str,
    path: str,
    tree: list[TreeEntry] | None,
    *,
    keep_manifest: bool = True,
) -> ManifestReport:
    """The eval set keyed by *path* at *commit*, read from the newest-named manifest
    there, among the files *tree* lists when one is given: found, missing, invalid."""
    listed = None if tree is None else {e.path for e in tree if e.kind == "blob"}
    names = [n for n in manifest_candidates(path) if listed is None or n in listed]
    path = canonical_manifest_path(path)
    missing = None
    workflow = None
    for name in names:
        try:
            raw = await github.read_file(
                token, source.full_name, name, commit, MAX_MANIFEST_BYTES
            )
        except GithubFileMissing as exc:
            missing = missing or exc
            continue
        except ValueError as exc:
            return ManifestReport(
                "invalid", commit, _bounded_reason(str(exc)), path=path, tree=tree
            )
        try:
            manifest = parse_manifest(raw)
            break
        except WorkflowManifest as exc:
            workflow = workflow or str(exc)
        except ManifestInvalid as exc:
            return ManifestReport(
                "invalid", commit, _bounded_reason(str(exc)), path=path, tree=tree
            )
    else:
        reason = str(missing) if missing else f"no {path} at {commit}"
        return ManifestReport(
            "missing",
            commit,
            _bounded_reason(workflow or reason),
            path=None if workflow and tree is not None else path,
            tree=tree,
        )
    digest = "sha256:" + sha256(raw).hexdigest()
    tasks_root = manifest.tasks_root
    if not keep_manifest:
        return ManifestReport(
            "found",
            commit,
            path=path,
            tree=tree,
            manifest_digest=digest,
            tasks_root_path=tasks_root,
        )
    return ManifestReport(
        "found",
        commit,
        manifest=manifest,
        path=path,
        tree=tree,
        manifest_digest=digest,
        tasks_root_path=tasks_root,
    )


async def manifest_at(
    source: RepoSource, github: GithubApp, token: str, ref: str, path: str
) -> ManifestReport:
    """The one eval set whose manifest is at *path* at *ref*."""
    try:
        commit = await github.head_commit(token, source.full_name, ref)
    except GithubFileMissing as exc:
        return ManifestReport("missing", reason=_bounded_reason(str(exc)), path=path)
    return await _read_set(source, github, token, commit, path, None)


def _manifests_listed(tree: list[TreeEntry]) -> list[str]:
    """One manifest per eval set in the tree, in set order, the newest-named where a
    folder holds both; a path an import or link cannot name is skipped."""
    rank = {name: order for order, name in enumerate(MANIFEST_NAMES)}
    found: dict[str, str] = {}
    for entry in sorted(
        (e for e in tree if e.kind == "blob" and PurePosixPath(e.path).name in rank),
        key=lambda e: rank[PurePosixPath(e.path).name],
    ):
        key = canonical_manifest_path(entry.path)
        if nameable_manifest_path(key):
            found.setdefault(key, entry.path)
    return [found[key] for key in sorted(found)]


async def eval_sets(
    source: RepoSource,
    github: GithubApp,
    token: str,
    ref: str,
    *,
    keep_manifests: bool = True,
) -> list[ManifestReport]:
    """Each eval set at *ref*: every `se.toml` (or older-named manifest) in the tree for
    a source left at the default path, else its own file; with none, `evals/`."""
    try:
        commit = await github.head_commit(token, source.full_name, ref)
    except GithubFileMissing as exc:
        return [
            ManifestReport(
                "missing", reason=_bounded_reason(str(exc)), path=source.manifest_path
            )
        ]
    if canonical_manifest_path(source.manifest_path) != DEFAULT_MANIFEST_PATH:
        return [
            await _read_set(
                source,
                github,
                token,
                commit,
                source.manifest_path,
                None,
                keep_manifest=keep_manifests,
            )
        ]
    tree = await _tree_or_none(github, token, source.full_name, commit)
    # Review note (eval sets): every set is read, one at a time, with no cap or pool.
    # Each is one 64 KiB read of the owner's own repository, which holds a few sets;
    # a cap is a new refusal, and none is added without a measured reason.
    # A truncated tree lists nothing, so only the root manifest is read.
    paths = [DEFAULT_MANIFEST_PATH] if tree is None else _manifests_listed(tree)
    reports = [
        await _read_set(
            source, github, token, commit, p, tree, keep_manifest=keep_manifests
        )
        for p in paths
    ]
    sets = [report for report in reports if report.path is not None]
    if not sets:
        reason = f"no {DEFAULT_MANIFEST_PATH} in the repository"
        return [
            ManifestReport(
                "missing", commit, reason, path=DEFAULT_MANIFEST_PATH, tree=tree
            )
        ]
    return sets


async def commit_tree(
    report: ManifestReport, github: GithubApp, token: str, full_name: str
) -> list[TreeEntry]:
    """The tree at the report's commit: the one discovery listed, or a fresh read
    (`GithubFileMissing`, or ValueError when GitHub truncates it)."""
    if report.tree is not None:
        return report.tree
    assert report.commit is not None
    return await github.tree(token, full_name, report.commit)


def snapshot_event_ids(
    event: str, payload: dict[str, Any]
) -> tuple[list[int], list[int]]:
    """Repository ids and installation ids one GitHub delivery makes stale."""
    repository = payload.get("repository") or {}
    repo_id = repository.get("id")
    if event == "push":
        branch = repository.get("default_branch")
        return (
            [repo_id]
            if isinstance(repo_id, int) and payload.get("ref") == f"refs/heads/{branch}"
            else [],
            [],
        )
    if event == "repository":
        action = payload.get("action")
        if action in {"edited", "renamed", "transferred", "privatized", "deleted"}:
            return ([repo_id] if isinstance(repo_id, int) else []), []
        return [], []
    if event == "installation_repositories":
        changed = [
            repository["id"]
            for key in ("repositories_added", "repositories_removed")
            for repository in payload.get(key) or []
            if isinstance(repository, dict) and isinstance(repository.get("id"), int)
        ]
        return changed, []
    if event == "installation":
        installation = payload.get("installation") or {}
        installation_id = installation.get("id")
        return ([], [installation_id] if isinstance(installation_id, int) else [])
    return [], []


async def mark_snapshot_stale(
    session: AsyncSession, event: str, payload: dict[str, Any]
) -> list[UUID]:
    """Stamp the matching rows stale and return their ids for a refresh start."""
    repo_ids, installation_ids = snapshot_event_ids(event, payload)
    if not repo_ids and not installation_ids:
        return []
    statement = (
        sa.update(RepoSource)
        .where(
            sa.or_(
                RepoSource.github_repo_id.in_(repo_ids) if repo_ids else sa.false(),
                RepoSource.installation_id.in_(installation_ids)
                if installation_ids
                else sa.false(),
            )
        )
        .values(snapshot_stale_at=sa.func.now())
        .returning(RepoSource.source_id)
    )
    return list((await session.scalars(statement)).all())


def headline_of(reports: list[ManifestReport]) -> Headline:
    """The report and reason that headline a read: one set always shows its reason,
    several the first found set's, else the first set's."""
    only = reports[0] if len(reports) == 1 else None
    found = next((report for report in reports if report.status == "found"), None)
    report = only or found or reports[0]
    return Headline(report, report.reason if only or found is None else None)


#: Storage review 2026-12-04 (STA-216): a 64 KiB manifest with 32,700 bad arms made a
#: 2.18 MB validation reason; store at most this prefix, never the whole.
SNAPSHOT_REASON_LIMIT = 2_000
#: Storage review 2026-12-04 (STA-216): 5,000 capped reasons serialized to 10.3 MB;
#: a payload over this budget stays out of the row and its marker stays for later.
SNAPSHOT_MAX_BYTES = 1_048_576


def _bounded_reason(reason: str | None) -> str | None:
    """A read or stored reason, cut to the storage review's bound."""
    if reason is None or len(reason) <= SNAPSHOT_REASON_LIMIT:
        return reason
    return reason[: SNAPSHOT_REASON_LIMIT - 1] + "…"


def snapshot_of(reports: list[ManifestReport]) -> dict[str, Any] | None:
    """The stored snapshot's sets: each set's path, status and reason, never the parsed
    manifest; an aggregate over budget is not stored."""
    sets = [
        {
            "path": report.path,
            "status": report.status,
            "reason": _bounded_reason(report.reason),
        }
        for report in reports
        if report.path is not None
    ]
    headline = headline_of(reports)
    payload = {
        "status": headline.report.status,
        "commit": reports[0].commit,
        "reason": _bounded_reason(headline.reason),
        "sets": sets,
    }
    if len(json.dumps(payload, separators=(",", ":")).encode()) > SNAPSHOT_MAX_BYTES:
        return None
    return payload


async def load_repo_source_by_id(session: AsyncSession, source_id: UUID) -> RepoSource:
    """Load a source by id for the worker's event-driven refresh."""
    source = await session.get(
        RepoSource, source_id, options=[undefer(RepoSource.snapshot)]
    )
    if source is None:
        raise RepoSourceNotFound("no such repository source")
    return source


async def read_sets(
    session: AsyncSession,
    source: RepoSource,
    github: GithubApp,
    *,
    ref: str | None = None,
    reads: asyncio.Semaphore | None = None,
    keep_manifests: bool = True,
) -> list[ManifestReport]:
    """The source's eval sets at *ref* (its default branch when None); a repository
    renamed or given a new default branch on GitHub is refreshed first."""
    stale_at = source.snapshot_stale_at if ref is None else None
    # The snapshot seen, so a read begun before another store cannot publish over it.
    seen_snapshot = source.snapshot if ref is None else None
    try:
        async with reads or nullcontext():
            token = await authorize_source(session, source, github)
            reports = await eval_sets(
                source,
                github,
                token,
                ref or source.default_branch,
                keep_manifests=keep_manifests,
            )
    except SourceUnavailable as exc:
        reports = [ManifestReport(exc.status, reason=_bounded_reason(str(exc)))]
    if ref is None:
        payload = snapshot_of(reports)
        matches = (
            RepoSource.source_id == source.source_id,
            RepoSource.snapshot_stale_at.is_not_distinct_from(stale_at),
            RepoSource.snapshot.is_not_distinct_from(seen_snapshot),
            RepoSource.manifest_path == source.manifest_path,
        )
        if payload is not None:
            cleared = cast(
                CursorResult[Any],
                await session.execute(
                    sa.update(RepoSource)
                    .where(*matches)
                    .values(snapshot=payload, snapshot_stale_at=None)
                ),
            )
            if cleared.rowcount:
                source.snapshot = payload
                source.snapshot_stale_at = None
            await session.flush()
        elif stale_at is None:
            # Mark a clean row stale once; an already-stale marker must not move,
            # so a completed fallback read cannot trigger itself again.
            now = datetime.now(UTC)
            marked = cast(
                CursorResult[Any],
                await session.execute(
                    sa.update(RepoSource).where(*matches).values(snapshot_stale_at=now)
                ),
            )
            if marked.rowcount:
                source.snapshot_stale_at = now
    return reports


def github_app_config(settings: ApiSettings) -> GithubAppConfig | None:
    """The GitHub App from `GE_API_GITHUB_APP_*`, or None when any part is unset."""
    key, secret = settings.github_app_private_key, settings.github_app_client_secret
    slug, client_id = settings.github_app_slug, settings.github_app_client_id
    if not (settings.github_app_id and slug and client_id and key and secret):
        return None
    return GithubAppConfig(
        app_id=settings.github_app_id,
        slug=slug,
        private_key=key.get_secret_value(),
        client_id=client_id,
        client_secret=secret.get_secret_value(),
    )
