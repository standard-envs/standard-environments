"""Connect GitHub repositories through the platform's GitHub App and read their
`ge.toml`; stage 1 of repositories as task sources."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

import httpx
from fastapi import APIRouter, HTTPException, Query, status

from ge_api.deps import ApiConfig, CurrentUser, DbSession, Github
from ge_api.schemas import (
    GithubConnectRead,
    GithubConnectRequest,
    GithubInstallRead,
    GithubRepositoryRead,
    RepoManifestRead,
    RepoSourceCreate,
    RepoSourceRead,
)
from ge_api.services.repo_sources import (
    RepoSourceNotFound,
    RepoSourceRefused,
    add_repo_source,
    connect_installation,
    delete_repo_source,
    list_repo_sources,
    load_repo_source,
    read_manifest,
)
from ge_core.github_app import GithubAuthorizationFailed, GithubInstallationGone

router = APIRouter(prefix="/repo-sources", tags=["repo-sources"])


def _not_found(exc: RepoSourceNotFound) -> HTTPException:
    """A 404 carrying the service's message."""
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.get(
    "/github/install",
    response_model=GithubInstallRead,
    summary="Where to install the platform's GitHub App",
)
async def github_install(
    principal: CurrentUser, config: ApiConfig
) -> GithubInstallRead:
    """The App's install page; 503 when this deployment has no App."""
    if not config.github_app_slug:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="GitHub repositories are not configured on this deployment",
        )
    return GithubInstallRead(
        install_url=f"https://github.com/apps/{config.github_app_slug}/installations/new"
    )


@router.post(
    "/github/connect",
    response_model=GithubConnectRead,
    summary="Prove access to an App installation and list its repositories",
)
async def github_connect(
    principal: CurrentUser,
    session: DbSession,
    github: Github,
    body: GithubConnectRequest,
) -> GithubConnectRead:
    """Exchanges the redirect's code, keeps the installation only if GitHub lists it
    for this user, and records the repositories they reach there."""
    try:
        installation, repositories = await connect_installation(
            session,
            principal,
            github,
            code=body.code,
            installation_id=body.installation_id,
        )
    except GithubAuthorizationFailed as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
        ) from exc
    await session.commit()
    return GithubConnectRead(
        installation_id=installation.installation_id,
        account_login=installation.account_login,
        account_type=installation.account_type,
        repositories=[GithubRepositoryRead.model_validate(r) for r in repositories],
    )


@router.post(
    "",
    response_model=RepoSourceRead,
    status_code=status.HTTP_201_CREATED,
    summary="Connect a repository the caller reaches through the App",
)
async def create_repo_source(
    principal: CurrentUser, session: DbSession, github: Github, body: RepoSourceCreate
) -> RepoSourceRead:
    """Checked against the caller's grant and against GitHub by repository id."""
    try:
        row = await add_repo_source(
            session,
            principal,
            github,
            installation_id=body.installation_id,
            github_repo_id=body.github_repo_id,
            full_name=body.full_name,
            manifest_path=body.manifest_path,
        )
    except RepoSourceRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
        ) from exc
    except GithubInstallationGone as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    await session.commit()
    return RepoSourceRead.model_validate(row)


@router.get(
    "", response_model=list[RepoSourceRead], summary="The caller's repositories"
)
async def list_sources(
    principal: CurrentUser, session: DbSession
) -> list[RepoSourceRead]:
    """Only the caller's own, newest first."""
    rows = await list_repo_sources(session, principal)
    return [RepoSourceRead.model_validate(row) for row in rows]


@router.get(
    "/{source_id}", response_model=RepoSourceRead, summary="One connected repository"
)
async def read_source(
    principal: CurrentUser, session: DbSession, source_id: UUID
) -> RepoSourceRead:
    """The source to its owner or an admin; anyone else gets 404."""
    try:
        return RepoSourceRead.model_validate(
            await load_repo_source(session, principal, source_id)
        )
    except RepoSourceNotFound as exc:
        raise _not_found(exc) from exc


@router.delete(
    "/{source_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Forget a connected repository",
)
async def remove_source(
    principal: CurrentUser, session: DbSession, source_id: UUID
) -> None:
    """The App stays installed on GitHub; removing it there is the user's choice."""
    try:
        await delete_repo_source(session, principal, source_id)
    except RepoSourceNotFound as exc:
        raise _not_found(exc) from exc
    await session.commit()


@router.get(
    "/{source_id}/manifest",
    response_model=RepoManifestRead,
    summary="The repository's ge.toml at a commit",
)
async def read_source_manifest(
    principal: CurrentUser,
    session: DbSession,
    github: Github,
    source_id: UUID,
    ref: Annotated[str | None, Query(min_length=1, max_length=255)] = None,
) -> RepoManifestRead:
    """Found, missing, invalid with the reason, or disconnected when the App is gone."""
    try:
        source = await load_repo_source(session, principal, source_id)
    except RepoSourceNotFound as exc:
        raise _not_found(exc) from exc
    try:
        report = await read_manifest(source, github, ref=ref)
    except httpx.HTTPStatusError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"GitHub answered {exc.response.status_code}",
        ) from exc
    return RepoManifestRead(
        status=report.status,
        commit=report.commit,
        reason=report.reason,
        manifest=report.manifest.model_dump(by_alias=True) if report.manifest else None,
    )
