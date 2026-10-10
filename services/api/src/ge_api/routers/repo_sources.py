"""Connect GitHub repositories through the platform's GitHub App and read their
`ge.toml`; stage 1 of repositories as task sources."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

import httpx
from fastapi import APIRouter, HTTPException, Query, status

from ge_api.deps import CurrentUser, DbSession, Github
from ge_api.schemas import (
    GithubConnectRead,
    GithubConnectRequest,
    GithubInstallationRead,
    GithubRepositoryRead,
    GithubStartRead,
    RepoManifestRead,
    RepoSourceCreate,
    RepoSourceRead,
)
from ge_api.services.repo_sources import (
    RepoSourceNotFound,
    RepoSourceRefused,
    add_repo_source,
    connect_github,
    delete_repo_source,
    list_repo_sources,
    load_repo_source,
    read_manifest,
)
from ge_core.github_app import (
    GithubAuthorizationFailed,
    GithubInstallationGone,
    authorize_url,
    check_install_state,
    install_state,
    install_url,
)

router = APIRouter(prefix="/repo-sources", tags=["repo-sources"])


def _not_found(exc: RepoSourceNotFound) -> HTTPException:
    """A 404 carrying the service's message."""
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


def _github_failed(exc: httpx.HTTPError) -> HTTPException:
    """A 502 for GitHub answering an error or not answering; the caller may retry."""
    answered = (
        f"GitHub answered {exc.response.status_code}"
        if isinstance(exc, httpx.HTTPStatusError)
        else "GitHub did not answer"
    )
    return HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=answered)


@router.get(
    "/github/start",
    response_model=GithubStartRead,
    summary="Where to send the caller to connect GitHub",
)
async def github_start(principal: CurrentUser, github: Github) -> GithubStartRead:
    """GitHub's sign-in (which returns whether or not the App is installed) and the
    install page, both with a `state` only this caller can complete."""
    state = install_state(github.config, principal.user_id)
    return GithubStartRead(
        authorize_url=authorize_url(github.config, state),
        install_url=install_url(github.config, state),
    )


@router.post(
    "/github/connect",
    response_model=GithubConnectRead,
    summary="Prove which App installations the caller may use",
)
async def github_connect(
    principal: CurrentUser,
    session: DbSession,
    github: Github,
    body: GithubConnectRequest,
) -> GithubConnectRead:
    """Exchanges GitHub's code and records a grant per installation GitHub lists for
    this user, with the repositories they reach there."""
    try:
        check_install_state(github.config, principal.user_id, body.state)
        connection = await connect_github(session, principal, github, code=body.code)
    except GithubAuthorizationFailed as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
        ) from exc
    except httpx.HTTPError as exc:
        raise _github_failed(exc) from exc
    await session.commit()
    return GithubConnectRead(
        installations=[
            GithubInstallationRead(
                installation_id=installation.installation_id,
                account_login=installation.account_login,
                account_type=installation.account_type,
                repositories=[
                    GithubRepositoryRead.model_validate(r) for r in repositories
                ],
            )
            for installation, repositories in connection.installations
        ]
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
    except httpx.HTTPError as exc:
        raise _github_failed(exc) from exc
    await session.commit()
    return RepoSourceRead.model_validate(row)


@router.get(
    "", response_model=list[RepoSourceRead], summary="The caller's repositories"
)
async def list_sources(
    principal: CurrentUser,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[RepoSourceRead]:
    """Only the caller's own, newest *limit* first."""
    rows = await list_repo_sources(session, principal, limit=limit)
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
    # Review note (PR 797): the session is held through a few short GitHub calls, as
    # routes with short external calls do (endpoints, judges); only long streams release
    # it early (PR 103). Starving the pool needs an invited user flooding the API.
    try:
        report = await read_manifest(session, source, github, ref=ref)
    except httpx.HTTPError as exc:
        raise _github_failed(exc) from exc
    await session.commit()
    return RepoManifestRead(
        status=report.status,
        commit=report.commit,
        reason=report.reason,
        manifest=report.manifest.model_dump(by_alias=True) if report.manifest else None,
        full_name=source.full_name,
        default_branch=source.default_branch,
    )
