"""Connect GitHub repositories through the platform's GitHub App and read their
`ge.toml`; stage 1 of repositories as task sources."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

import httpx
from fastapi import APIRouter, HTTPException, Query, status

from ge_api.db.tables import RepoBenchmark, RepoImport, RepoImportTask, RepoSource
from ge_api.deps import (
    Contributor,
    CurrentUser,
    DbSession,
    Github,
    GithubCallback,
    ImportStarter,
)
from ge_api.schemas import (
    GithubConnectRead,
    GithubConnectRequest,
    GithubInstallationRead,
    GithubRepositoryRead,
    GithubStartRead,
    RepoBenchmarkLink,
    RepoBenchmarkRead,
    RepoImportRead,
    RepoImportTaskRead,
    RepoManifestRead,
    RepoSourceCreate,
    RepoSourceRead,
)
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkNotFound,
)
from ge_api.services.repo_imports import (
    RepoImportNotFound,
    RepoImportRefused,
    abandon_import,
    benchmark_links,
    import_with_tasks,
    link_benchmark,
    list_imports,
    make_current,
    start_import,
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
    GithubRepositoryUnavailable,
    authorize_url,
    check_install_state,
    install_state,
    install_url,
)

router = APIRouter(prefix="/repo-sources", tags=["repo-sources"])


def _not_found(exc: RepoSourceNotFound) -> HTTPException:
    """A 404 carrying the service's message."""
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


def _source_read(row: RepoSource, link: RepoBenchmark | None) -> RepoSourceRead:
    """The source with the benchmark it keeps, if any."""
    return RepoSourceRead.model_validate(row).model_copy(
        update={
            "benchmark_id": link.benchmark_id if link else None,
            "current_import_id": link.import_id if link else None,
        }
    )


def _import_read(item: RepoImport, tasks: list[RepoImportTask]) -> RepoImportRead:
    """One import with its task folders."""
    # The column is text under a CHECK; validation holds it to the read's literal.
    return RepoImportRead.model_validate(
        {
            "import_id": item.import_id,
            "source_id": item.source_id,
            "commit_sha": item.commit_sha,
            "state": item.state,
            "reason": item.reason,
            "created_at": item.created_at,
            "finished_at": item.finished_at,
            "tasks": [RepoImportTaskRead.model_validate(row) for row in tasks],
        }
    )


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
async def github_start(
    principal: CurrentUser, github: Github, callback: GithubCallback = None
) -> GithubStartRead:
    """GitHub's sign-in (which returns whether or not the App is installed) and the
    install page, both with a `state` only this caller can complete."""
    state = install_state(github.config, principal.user_id)
    return GithubStartRead(
        authorize_url=authorize_url(github.config, state, callback),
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
    links = await benchmark_links(session, [row.source_id])
    return _source_read(row, links.get(row.source_id))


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
    links = await benchmark_links(session, [row.source_id for row in rows])
    return [_source_read(row, links.get(row.source_id)) for row in rows]


@router.get(
    "/{source_id}", response_model=RepoSourceRead, summary="One connected repository"
)
async def read_source(
    principal: CurrentUser, session: DbSession, source_id: UUID
) -> RepoSourceRead:
    """The source to its owner or an admin; anyone else gets 404."""
    try:
        row = await load_repo_source(session, principal, source_id)
    except RepoSourceNotFound as exc:
        raise _not_found(exc) from exc
    links = await benchmark_links(session, [row.source_id])
    return _source_read(row, links.get(row.source_id))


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
        path=report.path,
        full_name=source.full_name,
        default_branch=source.default_branch,
    )


@router.post(
    "/{source_id}/imports",
    response_model=RepoImportRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Import the default branch's committed eval tasks",
)
async def create_import(
    principal: Contributor,
    session: DbSession,
    github: Github,
    start: ImportStarter,
    source_id: UUID,
) -> RepoImportRead:
    """Always the newest commit; the task folders are read after this returns."""
    try:
        item = await start_import(session, principal, source_id, github)
    except RepoSourceNotFound as exc:
        raise _not_found(exc) from exc
    except (
        RepoImportRefused,
        GithubInstallationGone,
        GithubRepositoryUnavailable,
    ) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except httpx.HTTPError as exc:
        raise _github_failed(exc) from exc
    await session.commit()
    read = _import_read(*await import_with_tasks(session, item.import_id))
    try:
        await start(item.import_id)
    except Exception as exc:
        # Nothing will read the folders, so the import must not hold the running slot.
        reason = await abandon_import(session, item)
        await session.commit()
        if reason is not None:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, detail=reason
            ) from exc
    return read


@router.get(
    "/{source_id}/imports",
    response_model=list[RepoImportRead],
    summary="The repository's newest imports",
)
async def read_imports(
    principal: CurrentUser,
    session: DbSession,
    source_id: UUID,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> list[RepoImportRead]:
    """Newest first, each with its task folders."""
    # Review note (PR 804): no cursor on purpose; backing out targets recent commits,
    # and an older commit comes back by reverting it on GitHub and importing again.
    try:
        imports = await list_imports(session, principal, source_id, limit)
    except RepoSourceNotFound as exc:
        raise _not_found(exc) from exc
    return [_import_read(item, tasks) for item, tasks in imports]


@router.post(
    "/{source_id}/imports/{import_id}/current",
    response_model=RepoBenchmarkRead,
    summary="Move the repository's benchmark to a finished import",
)
async def make_import_current(
    principal: Contributor, session: DbSession, source_id: UUID, import_id: UUID
) -> RepoBenchmarkRead:
    """Backs out to an earlier commit; the next import returns to the newest."""
    try:
        link = await make_current(session, principal, source_id, import_id)
    except (RepoSourceNotFound, RepoImportNotFound) as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except RepoImportRefused as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    await session.commit()
    return RepoBenchmarkRead.model_validate(link)


@router.put(
    "/{source_id}/benchmark",
    response_model=RepoBenchmarkRead,
    summary="Keep a custom benchmark on this repository's imports",
)
async def put_benchmark(
    principal: Contributor,
    session: DbSession,
    source_id: UUID,
    body: RepoBenchmarkLink,
) -> RepoBenchmarkRead:
    """The benchmark takes the newest finished import now, and each later one."""
    try:
        link = await link_benchmark(session, principal, source_id, body.benchmark_id)
    except (RepoSourceNotFound, CustomBenchmarkNotFound) as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except (RepoImportRefused, CustomBenchmarkConflict) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    await session.commit()
    return RepoBenchmarkRead.model_validate(link)
