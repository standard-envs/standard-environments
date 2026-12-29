"""Connect GitHub repositories through the platform's GitHub App and read their
`se.toml`; stage 1 of repositories as task sources."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any
from uuid import UUID

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Query, status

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
    EvalFileRead,
    EvalTreeFileRead,
    EvalTreeRead,
    GithubConnectRead,
    GithubConnectRequest,
    GithubInstallationRead,
    GithubRepositoryRead,
    GithubStartRead,
    RepoBenchmarkLink,
    RepoBenchmarkRead,
    RepoImportCreate,
    RepoImportRead,
    RepoImportTaskRead,
    RepoManifestRead,
    RepoSetBenchmarkRead,
    RepoSetRead,
    RepoSourceCreate,
    RepoSourceRead,
    RepoSourceTreeRead,
)
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkNotFound,
)
from ge_api.services.eval_tree import (
    EvalFolder,
    EvalTreeMissing,
    EvalTreeMoved,
    Published,
    read_eval_file,
    read_eval_tree,
)
from ge_api.services.repo_imports import (
    RepoImportNotFound,
    RepoImportRefused,
    abandon_import,
    benchmark_links,
    chosen_set,
    import_with_tasks,
    link_benchmark,
    list_imports,
    make_current,
    resolve_legacy,
    start_import,
)
from ge_api.services.repo_sources import (
    RepoSourceNotFound,
    RepoSourceRefused,
    SourceUnavailable,
    add_repo_source,
    connect_github,
    default_branch_tree,
    delete_repo_source,
    headline_of,
    list_repo_sources,
    load_own_repo_source,
    load_repo_source,
    read_sets,
)
from ge_cli_core.repo_manifest import RepoManifest, canonical_manifest_path
from ge_core.github_app import (
    FULL_NAME_PATTERN,
    GithubAuthorizationFailed,
    GithubFileMissing,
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


def _source_read(row: RepoSource, links: list[RepoBenchmark]) -> RepoSourceRead:
    """The source with the benchmark each of its eval sets keeps."""
    only = links[0] if len(links) == 1 else None
    return RepoSourceRead.model_validate(row).model_copy(
        update={
            "benchmarks": [
                RepoSetBenchmarkRead(
                    manifest_path=link.manifest_path,
                    benchmark_id=link.benchmark_id,
                    current_import_id=link.import_id,
                )
                for link in links
            ],
            "benchmark_id": only.benchmark_id if only else None,
            "current_import_id": only.import_id if only else None,
        }
    )


def _import_read(item: RepoImport, tasks: list[RepoImportTask]) -> RepoImportRead:
    """One import with its task folders."""
    # The column is text under a CHECK; validation holds it to the read's literal.
    return RepoImportRead.model_validate(
        {
            "import_id": item.import_id,
            "source_id": item.source_id,
            "manifest_path": item.manifest_path,
            "commit_sha": item.commit_sha,
            "state": item.state,
            "reason": item.reason,
            "created_at": item.created_at,
            "finished_at": item.finished_at,
            "tasks": [RepoImportTaskRead.model_validate(row) for row in tasks],
            "human_review_task_count": sum(
                row.review_snapshot is not None for row in tasks
            ),
        }
    )


def _dumped(manifest: RepoManifest | None) -> dict[str, Any] | None:
    """A manifest as the API shows it, under its TOML key names."""
    return manifest.model_dump(by_alias=True) if manifest else None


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
        connected = await connect_github(session, principal, github, code=body.code)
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
                    GithubRepositoryRead.model_validate(r).model_copy(
                        update={"added": r.github_repo_id in connected.added}
                    )
                    for r in repositories
                ],
            )
            for installation, repositories in connected.connection.installations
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
    return _source_read(row, links.get(row.source_id, []))


@router.get(
    "", response_model=list[RepoSourceRead], summary="The caller's repositories"
)
async def list_sources(
    principal: CurrentUser,
    session: DbSession,
    full_name: Annotated[str | None, Query(min_length=1)] = None,
) -> list[RepoSourceRead]:
    """Only the caller's own, newest first; `full_name` keeps those of that
    `owner/name`, ignoring case, as `se push --repo` asks."""
    rows = await list_repo_sources(session, principal, full_name=full_name)
    links = await benchmark_links(session, [row.source_id for row in rows])
    return [_source_read(row, links.get(row.source_id, [])) for row in rows]


def _published(
    path: Annotated[EvalFolder, Query()],
    repository_id: Annotated[int | None, Query(gt=0)] = None,
    repository: Annotated[str | None, Query(pattern=FULL_NAME_PATTERN)] = None,
) -> Published:
    """The receipt's folder and repository, by its id or, without one, its name."""
    if repository_id is None and repository is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="give the receipt's repository_id, or its repository",
        )
    return Published(path, repository_id, repository)


PublishedEval = Annotated[Published, Depends(_published)]
#: A full commit id, never a branch or a short id, which can come to name another.
Revision = Annotated[str, Query(pattern=r"^[0-9a-f]{40}$")]


@contextmanager
def _eval_read() -> Iterator[None]:
    """The answers both committed-eval reads give for what stops them."""
    try:
        yield
    except (RepoSourceNotFound, EvalTreeMissing) as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except (SourceUnavailable, EvalTreeMoved, GithubFileMissing) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except httpx.HTTPError as exc:
        raise _github_failed(exc) from exc


# Both are named before `/{source_id}`, which would take `eval-tree` for an id.
@router.get(
    "/eval-tree",
    response_model=EvalTreeRead,
    summary="A committed eval's files, by its publication receipt",
)
async def read_committed_eval(
    principal: CurrentUser,
    session: DbSession,
    github: Github,
    published: PublishedEval,
    revision: Revision | None = None,
) -> EvalTreeRead:
    """The repository's owner only; 409 when the default branch is not at *revision*
    or GitHub no longer lets the owner read it."""
    with _eval_read():
        tree = await read_eval_tree(session, principal, github, published, revision)
    await session.commit()
    return EvalTreeRead(
        source_id=tree.source_id,
        full_name=tree.full_name,
        path=tree.path,
        revision=tree.revision,
        files=[
            EvalTreeFileRead(path=path, size=entry.size)
            for path, entry in tree.files.items()
        ],
    )


@router.get(
    "/eval-tree/file",
    response_model=EvalFileRead,
    summary="One file of a committed eval, at the revision its list gave",
)
async def read_committed_eval_file(
    principal: CurrentUser,
    session: DbSession,
    github: Github,
    published: PublishedEval,
    revision: Revision,
    file: Annotated[str, Query(min_length=1)],
) -> EvalFileRead:
    """A listed file's text, credentials masked and cut at 256 KiB; 409 as the list."""
    with _eval_read():
        found = await read_eval_file(
            session, principal, github, published, revision, file
        )
    await session.commit()
    return EvalFileRead.model_validate(found)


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
    return _source_read(row, links.get(row.source_id, []))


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
    summary="The repository's eval sets, each a se.toml, at a commit",
)
async def read_source_manifest(
    principal: CurrentUser,
    session: DbSession,
    github: Github,
    source_id: UUID,
    ref: Annotated[str | None, Query(min_length=1, max_length=255)] = None,
) -> RepoManifestRead:
    """Found, missing, invalid with the reason, or disconnected when the App is gone."""
    # Review note (PR 797): the session is held through a few short GitHub calls, as
    # routes with short external calls do (endpoints, judges); only long streams release
    # it early (PR 103). Starving the pool needs an invited user flooding the API.
    try:
        source = await load_repo_source(session, principal, source_id)
        reports = await read_sets(session, source, github, ref=ref)
    except RepoSourceNotFound as exc:
        raise _not_found(exc) from exc
    except httpx.HTTPError as exc:
        raise _github_failed(exc) from exc
    # Imports and links from before eval sets are named from the default branch's sets
    # only, the sets their imports read; another ref's sets may sit elsewhere.
    if ref is None:
        await resolve_legacy(session, source.source_id, reports)
    await session.commit()
    # Only an unreadable repository's report has no path, and it holds no set.
    sets = [
        RepoSetRead.model_validate(
            {
                "path": report.path,
                "status": report.status,
                "reason": report.reason,
                "manifest": _dumped(report.manifest),
            }
        )
        for report in reports
        if report.path is not None
    ]
    only = reports[0] if len(reports) == 1 else None
    # Several sets read as found when one is, else as the first one's status and reason.
    headline = headline_of(reports)
    return RepoManifestRead(
        status=headline.report.status,
        commit=reports[0].commit,
        reason=headline.reason,
        manifest=_dumped(only.manifest) if only else None,
        path=only.path if only else None,
        sets=sets,
        full_name=source.full_name,
        default_branch=source.default_branch,
    )


@router.get(
    "/{source_id}/tree",
    response_model=RepoSourceTreeRead,
    summary="The files of the caller's repository, to pick a folder from",
)
async def read_source_tree(
    principal: CurrentUser, session: DbSession, github: Github, source_id: UUID
) -> RepoSourceTreeRead:
    """Its owner only; 409 when the App or its owner can no longer read it, or it has
    no commit."""
    # Review, shown intended: no refinement setting here (ADR-0088, 5). It reads only
    # the caller's own connection, as the manifest read does.
    try:
        source = await load_own_repo_source(session, principal, source_id)
        commit, tree = await default_branch_tree(session, source, github)
    except RepoSourceNotFound as exc:
        raise _not_found(exc) from exc
    except (SourceUnavailable, GithubFileMissing) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except httpx.HTTPError as exc:
        raise _github_failed(exc) from exc
    await session.commit()
    sizes = {entry.path: entry.size for entry in tree or () if entry.kind == "blob"}
    return RepoSourceTreeRead(
        commit=commit, truncated=tree is None, paths=list(sizes), sizes=sizes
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
    body: Annotated[RepoImportCreate | None, Body()] = None,
) -> RepoImportRead:
    """The newest commit of one eval set; its folders are read after this returns."""
    manifest_path = body.manifest_path if body else None
    try:
        item = await start_import(session, principal, source_id, github, manifest_path)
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
    manifest_path: Annotated[str | None, Query(min_length=1, max_length=255)] = None,
) -> list[RepoImportRead]:
    """Newest first, of one eval set when *manifest_path* names it, each with its
    task folders."""
    # Review note (PR 804): no cursor on purpose; backing out targets recent commits,
    # and an older commit comes back by reverting it on GitHub and importing again.
    try:
        imports = await list_imports(
            session,
            principal,
            source_id,
            limit,
            None if manifest_path is None else canonical_manifest_path(manifest_path),
        )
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
    summary="Keep a custom benchmark on one eval set's imports",
)
async def put_benchmark(
    principal: Contributor,
    session: DbSession,
    github: Github,
    source_id: UUID,
    body: RepoBenchmarkLink,
) -> RepoBenchmarkRead:
    """The benchmark takes the set's newest finished import now, and each later one."""
    try:
        source = await load_repo_source(session, principal, source_id)
        chosen = await chosen_set(session, source, github, body.manifest_path)
        link = await link_benchmark(
            session, principal, source_id, body.benchmark_id, chosen.path
        )
    except (RepoSourceNotFound, CustomBenchmarkNotFound) as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except (RepoImportRefused, CustomBenchmarkConflict) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except httpx.HTTPError as exc:
        raise _github_failed(exc) from exc
    await session.commit()
    return RepoBenchmarkRead.model_validate(link)
