"""Repositories users connect through the platform's GitHub App, and their manifests."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from pathlib import PurePosixPath
from typing import Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import GithubInstallationGrant, RepoSource
from ge_api.settings import ApiSettings

# Review note (PR 797): no port here, like credentials.py and workos_http.py; the
# concrete client is injected per request through `deps.Github`, which tests replace.
from ge_core.github_app import (
    Connection,
    GithubApp,
    GithubAppConfig,
    GithubFileMissing,
    GithubInstallationGone,
    GithubRepositoryUnavailable,
    TreeEntry,
)
from ge_core.ports.identity import Principal
from ge_core.repo_manifest import (
    DEFAULT_MANIFEST_PATH,
    MAX_MANIFEST_BYTES,
    ManifestInvalid,
    RepoManifest,
    parse_manifest,
)

__all__ = [
    "ManifestReport",
    "SourceUnavailable",
    "RepoSourceNotFound",
    "RepoSourceRefused",
    "add_repo_source",
    "authorize_source",
    "connect_github",
    "delete_repo_source",
    "list_repo_sources",
    "load_repo_source",
    "commit_tree",
    "manifest_at",
    "read_manifest",
]


#: How long a grant can add repositories; access GitHub listed may since be revoked.
GRANT_LIFETIME = timedelta(hours=1)


class RepoSourceNotFound(LookupError):
    """No source by that id that the caller may read."""


class RepoSourceRefused(ValueError):
    """The caller has not proven access to that installation or repository."""


async def connect_github(
    session: AsyncSession, principal: Principal, github: GithubApp, *, code: str
) -> Connection:
    """Record a grant for every installation of the App the caller may use, with the
    repositories they reach there; a reconnect replaces earlier grants."""
    connection = await github.user_installations(code)
    found = connection.installations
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
    return connection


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
    statement = insert(RepoSource).values(values)
    source_id = await session.scalar(
        statement.on_conflict_do_update(
            index_elements=["owner_id", "github_repo_id"],
            set_={key: statement.excluded[key] for key in refreshed},
        ).returning(RepoSource.source_id)
    )
    row = await session.get(RepoSource, source_id, populate_existing=True)
    assert row is not None
    return row


async def load_repo_source(
    session: AsyncSession, principal: Principal, source_id: UUID
) -> RepoSource:
    """The source if the caller owns it or is an admin; anyone else gets not found."""
    query = sa.select(RepoSource).where(RepoSource.source_id == source_id)
    if not principal.is_admin:
        query = query.where(RepoSource.owner_id == principal.user_id)
    row = await session.scalar(query)
    if row is None:
        raise RepoSourceNotFound(f"no repository source {source_id}")
    return row


async def list_repo_sources(
    session: AsyncSession, principal: Principal, *, limit: int
) -> list[RepoSource]:
    """The caller's newest *limit* sources."""
    return list(
        await session.scalars(
            sa.select(RepoSource)
            .where(RepoSource.owner_id == principal.user_id)
            .order_by(RepoSource.created_at.desc(), RepoSource.source_id.desc())
            .limit(limit)
        )
    )


async def delete_repo_source(
    session: AsyncSession, principal: Principal, source_id: UUID
) -> None:
    """Forget a source; the App installation on GitHub is the user's to remove."""
    await session.delete(await load_repo_source(session, principal, source_id))


@dataclass(frozen=True, slots=True)
class ManifestReport:
    """What the manifest at a commit says, or why it cannot be read."""

    status: Literal["found", "missing", "invalid", "disconnected", "no-access"]
    commit: str | None = None
    reason: str | None = None
    manifest: RepoManifest | None = None
    #: Where the manifest was read: the source's path, or the one the tree holds.
    path: str | None = None
    #: The commit's tree when discovery listed it, so an import does not list it again.
    tree: list[TreeEntry] | None = None


class SourceUnavailable(RuntimeError):
    """The App is gone from the repository, or its owner may no longer read it;
    `status` is the `ManifestReport` status that says so."""

    def __init__(self, status: Literal["disconnected", "no-access"], reason: str):
        """Carry *status* beside the *reason* shown to the user."""
        super().__init__(reason)
        self.status = status


async def authorize_source(
    session: AsyncSession, source: RepoSource, github: GithubApp
) -> str:
    """A read token for *source* once GitHub confirms its owner may still read it, with
    a rename or new default branch since refreshed; `SourceUnavailable` otherwise."""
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
    if (repository.full_name, repository.default_branch) != (
        source.full_name,
        source.default_branch,
    ):
        source.full_name = repository.full_name
        source.default_branch = repository.default_branch
        await session.flush()
    return token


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


async def manifest_at(
    source: RepoSource, github: GithubApp, token: str, ref: str
) -> ManifestReport:
    """The manifest *token* reads at *ref* of *source*; a source left at the default
    path with no root `ge.toml` reads the one `ge.toml` anywhere in its tree."""
    commit: str | None = None
    path = source.manifest_path
    tree: list[TreeEntry] | None = None
    try:
        commit = await github.head_commit(token, source.full_name, ref)
        try:
            raw = await github.read_file(
                token, source.full_name, path, commit, MAX_MANIFEST_BYTES
            )
        except GithubFileMissing as missing:
            if path != DEFAULT_MANIFEST_PATH:
                raise
            tree = await _tree_or_none(github, token, source.full_name, commit)
            found = sorted(
                entry.path
                for entry in tree or []
                if entry.kind == "blob"
                and PurePosixPath(entry.path).name == DEFAULT_MANIFEST_PATH
            )
            # Several mean no choice was made, so none is read, as before discovery.
            if len(found) != 1:
                reason = (
                    "several ge.toml files, so none is read: " + ", ".join(found)
                    if found
                    else str(missing)
                )
                return ManifestReport(
                    status="missing", commit=commit, reason=reason, tree=tree
                )
            path = found[0]
            raw = await github.read_file(
                token, source.full_name, path, commit, MAX_MANIFEST_BYTES
            )
    except GithubFileMissing as exc:
        return ManifestReport(status="missing", commit=commit, reason=str(exc))
    # Review note (PR 797): the one ValueError expected here is read_file's size cap.
    # head_commit reads GitHub's commits API, which never answers 200 with non-JSON.
    except ValueError as exc:
        return ManifestReport(status="invalid", commit=commit, reason=str(exc))
    try:
        manifest = parse_manifest(raw)
    except ManifestInvalid as exc:
        return ManifestReport(status="invalid", commit=commit, reason=str(exc))
    return ManifestReport(
        status="found", commit=commit, manifest=manifest, path=path, tree=tree
    )


async def commit_tree(
    report: ManifestReport, github: GithubApp, token: str, full_name: str
) -> list[TreeEntry]:
    """The tree at the report's commit: the one discovery listed, or a fresh read
    (`GithubFileMissing`, or ValueError when GitHub truncates it)."""
    if report.tree is not None:
        return report.tree
    assert report.commit is not None
    return await github.tree(token, full_name, report.commit)


async def read_manifest(
    session: AsyncSession,
    source: RepoSource,
    github: GithubApp,
    *,
    ref: str | None = None,
) -> ManifestReport:
    """The source's manifest at *ref* (its default branch when None); a repository
    renamed or given a new default branch on GitHub is refreshed first."""
    try:
        token = await authorize_source(session, source, github)
    except SourceUnavailable as exc:
        return ManifestReport(status=exc.status, reason=str(exc))
    return await manifest_at(source, github, token, ref or source.default_branch)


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
