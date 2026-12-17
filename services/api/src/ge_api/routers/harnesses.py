"""Harness source browsing and private immutable source versions."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

import httpx
import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import RedirectResponse

from ge_api.db.tables import HarnessVersion
from ge_api.deps import ApiConfig, CoreServices, CurrentUser, DbSession, Github, Storage
from ge_api.routers.source_responses import (
    ARCHIVE_BODY,
    FILE_BODY,
    archive_response,
    file_response,
    meter_source_file,
)
from ge_api.services.harness_catalog import default_view
from ge_api.services.harness_sources import (
    SourceTree,
    installed_harbor_source,
    is_exact_commit,
    package_source_files,
    repository_name,
    source_file,
    source_location,
    source_tree,
)
from ge_api.services.harness_versions import (
    archive_bytes,
    ingest,
    owned,
    version_files,
)
from ge_api.services.harness_workers import source_stream, source_thread
from ge_api.services.local_transfer import (
    LocalTransfer,
    UploadBytes,
    paid_download,
    record_upload,
)
from ge_api.services.repo_sources import SourceUnavailable
from ge_cli_core.harness_package import (
    MAX_FILES,
    MAX_UNPACKED,
    entrypoint_path,
    pack,
    unpack,
    unpack_repository,
)

router = APIRouter(prefix="/harnesses", tags=["harnesses"])


class VersionRead(BaseModel):
    """Private version identity and metadata, with no mutable source reference."""

    model_config = ConfigDict(from_attributes=True)
    version_id: UUID
    name: str
    digest: str
    parent: str | None
    entrypoint: str | None
    upstream_url: str | None
    upstream_revision: str | None
    created_at: datetime


@router.get("/versions", response_model=list[VersionRead])
async def versions(
    principal: CurrentUser,
    session: DbSession,
    limit: int = Query(default=200, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    q: str = Query(default="", max_length=200),
) -> list[HarnessVersion]:
    """Page through the caller's snapshots, optionally filtering names literally."""
    return list(
        await session.scalars(
            sa.select(HarnessVersion)
            .where(
                HarnessVersion.owner_id == principal.user_id,
                HarnessVersion.name.icontains(q, autoescape=True),
            )
            .order_by(
                HarnessVersion.created_at.desc(), HarnessVersion.version_id.desc()
            )
            .limit(limit)
            .offset(offset)
        )
    )


@router.post(
    "/versions",
    response_model=VersionRead,
    status_code=201,
    openapi_extra={
        "requestBody": {
            "content": {
                "application/gzip": {"schema": {"type": "string", "format": "binary"}}
            },
            "required": True,
        }
    },
)
async def upload(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    request: Request,
    services: CoreServices,
    settings: ApiConfig,
) -> HarnessVersion:
    """Parse the caller's source archive as it arrives, then store it."""
    body = UploadBytes()
    try:
        # Review note: no upload slot or body deadline here or on the MCP push, on
        # purpose (STA-489): neither had a dated incident (CLAUDE.md Code rules 12, 14).
        # Leaving mid-body ends the parse; after the whole body it runs on, as before.
        files = await source_stream(unpack, body.count(request.stream()))
        row = await ingest(
            session,
            storage,
            principal.user_id,
            files,
            platform_key_prefix=services.settings.identity.api_key_prefix,
            settings=settings,
        )
    except (ValueError, UnicodeError) as exc:
        raise HTTPException(422, str(exc)) from exc
    await record_upload(
        session,
        principal.user_id,
        LocalTransfer.HARNESS_PUSH,
        row.version_id,
        body.received,
    )
    return row


@router.get(
    "/versions/{version_id}/archive",
    response_class=Response,
    responses=ARCHIVE_BODY,
)
async def download(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    version_id: UUID,
    settings: ApiConfig,
    request: Request,
) -> Response:
    """Download the exact version the caller owns."""
    row = await owned(session, principal.user_id, version_id, settings)
    transfer = (
        None
        if request.method == "HEAD"
        else await paid_download(
            session, principal.user_id, LocalTransfer.HARNESS_PULL, version_id
        )
    )
    await session.close()
    data = await archive_bytes(storage, row)
    return archive_response(data, f"{row.name}.tar.gz", transfer)


@router.head(
    "/versions/{version_id}/archive",
    response_class=Response,
)
async def download_head(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    version_id: UUID,
    settings: ApiConfig,
    request: Request,
) -> Response:
    """Verify private archive access and return GET headers without a response body."""
    return await download(principal, session, storage, version_id, settings, request)


class SourceUnavailableView(BaseModel):
    """The view `view=default` picked and why it has no source; no tree was read."""

    view: Literal["original", "adapter"]
    unavailable: str


@router.get(
    "/{name}/tree",
    response_model=SourceTree | SourceUnavailableView,
)
async def tree(
    principal: CurrentUser,
    session: DbSession,
    name: str,
    view: Literal["original", "adapter", "default"] = "original",
    refresh: bool = False,
    revision: str | None = None,
) -> SourceTree | SourceUnavailableView:
    """Expose source files independently of runtime availability; `default` reads the
    view a page opens on with none named, or says why it has no source here."""
    try:
        if view == "default":
            read, reason = await source_thread(default_view, name)
            if reason is not None:
                return SourceUnavailableView(view=read, unavailable=reason)
        else:
            read = view
        async with httpx.AsyncClient(timeout=30) as client:
            return await source_tree(session, client, name, read, refresh, revision)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except SourceUnavailable as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(
            502, "Source repository unavailable or rate limited; retry or open upstream"
        ) from exc


@router.get(
    "/{name}/archive",
    response_class=Response,
    responses=ARCHIVE_BODY,
)
async def source_archive(
    principal: CurrentUser,
    session: DbSession,
    request: Request,
    name: str,
    revision: str,
    view: Literal["original", "adapter"] = "original",
) -> Response:
    """Download the displayed source revision, separately from its Harbor adapter."""
    try:
        location = await source_thread(source_location, name, view)
        current_revision = location.revision
        if location.kind == "harbor":
            current_revision, contents = await source_thread(installed_harbor_source)
        elif location.kind == "ge":
            contents = await source_thread(package_source_files, location.paths)
        else:
            repo = repository_name(location.repository)
            if not is_exact_commit(revision):
                raise ValueError("Source downloads require an exact commit")
            return RedirectResponse(
                f"https://github.com/{repo}/archive/{revision}.tar.gz", status_code=303
            )
        if revision != current_revision:
            raise ValueError("Installed source changed; reload before downloading")
        transfer = (
            None
            if request.method == "HEAD"
            else await paid_download(
                session,
                principal.user_id,
                LocalTransfer.HARNESS_PULL,
                f"{name}@{revision}",
            )
        )
        await session.close()
        archive = await source_thread(pack, contents)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return archive_response(archive, f"{name}-{view}.tar.gz", transfer)


@router.head("/{name}/archive", response_class=Response)
async def source_archive_head(
    principal: CurrentUser,
    session: DbSession,
    request: Request,
    name: str,
    revision: str,
    view: Literal["original", "adapter"] = "original",
) -> Response:
    """Validate the same archive and return its GET headers without a response body."""
    return await source_archive(principal, session, request, name, revision, view)


@router.get(
    "/{name}/file",
    response_class=Response,
    responses=FILE_BODY,
)
async def file(
    principal: CurrentUser,
    session: DbSession,
    name: str,
    revision: str,
    path: str,
    view: Literal["original", "adapter"] = "original",
    raw: bool = False,
) -> Response:
    """Preview text or download bounded commit bytes as an opaque attachment."""
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            content = await source_file(client, name, view, revision, path)
        if not raw:
            content.decode("utf-8")
            if b"\x00" in content:
                raise ValueError("Binary file; use clone or download")
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except (ValueError, UnicodeError) as exc:
        raise HTTPException(422, str(exc)) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(
            502, "Source file unavailable; retry or open upstream"
        ) from exc
    response = Response(
        content,
        media_type="application/octet-stream" if raw else "text/plain",
        headers={
            "X-Content-Type-Options": "nosniff",
            **({"Content-Disposition": "attachment"} if raw else {}),
        },
    )
    if raw:
        return await meter_source_file(
            response,
            session,
            principal.user_id,
            LocalTransfer.HARNESS_PULL,
            f"{name}@{revision}",
        )
    return response


@router.get("/versions/{version_id}", response_model=VersionRead)
async def version(
    principal: CurrentUser, session: DbSession, settings: ApiConfig, version_id: UUID
) -> HarnessVersion:
    """Read owner-scoped metadata without upstream I/O, like the version list."""
    return await owned(
        session, principal.user_id, version_id, settings, verify_source=False
    )


@router.get(
    "/versions/{version_id}/tree",
    response_model=SourceTree,
)
async def private_tree(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    storage: Storage,
    version_id: UUID,
) -> SourceTree:
    """List immutable source files for the same browser used by upstream harnesses."""
    row = await owned(session, principal.user_id, version_id, settings)
    # Review finding (restore per-reader and per-process admission for source reads)
    # does not hold: STA-892 removed those slots because no dated incident backs them
    # (Code rule 12); a limit comes back only with the incident it answers.
    files = await version_files(storage, row)
    entrypoint = entrypoint_path(files, row.entrypoint)
    return SourceTree(
        sizes={path: len(content) for path, content in files.items()},
        kind="private",
        repository=row.upstream_url or "Private upload",
        revision=row.digest,
        paths=sorted(files),
        entrypoints=[entrypoint] if entrypoint else [],
        view="private",
    )


@router.get(
    "/versions/{version_id}/file",
    response_class=Response,
    responses=FILE_BODY,
)
async def private_file(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    storage: Storage,
    version_id: UUID,
    path: str,
    raw: bool = False,
) -> Response:
    """Preview text or download exact file bytes after the same source authorization."""
    row = await owned(session, principal.user_id, version_id, settings)
    response = file_response(await version_files(storage, row), path, raw)
    if raw:
        return await meter_source_file(
            response,
            session,
            principal.user_id,
            LocalTransfer.HARNESS_PULL,
            version_id,
        )
    return response


class RepositoryImport(BaseModel):
    """A user-selected connected repository and immutable-or-branch reference."""

    source_id: UUID
    ref: str | None = Field(default=None, max_length=1024)


@router.post(
    "/imports",
    response_model=VersionRead,
    status_code=201,
)
async def import_repository(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    github: Github,
    body: RepositoryImport,
    services: CoreServices,
    settings: ApiConfig,
) -> HarnessVersion:
    """Import a repository commit through the same packaging path as CLI push."""
    # Repository import has one HTTP caller; authorization, packaging and ingestion
    # already have shared helpers. Keep orchestration here until another caller exists.
    from ge_api.services.repo_sources import authorize_source_access, load_repo_source

    try:
        source = await load_repo_source(session, principal, body.source_id)
        await session.commit()
        token, repository = await authorize_source_access(source, github)
        revision = await github.head_commit(
            token, repository.full_name, body.ref or repository.default_branch
        )
        tree = await github.tree(token, repository.full_name, revision)
        if any(entry.kind == "commit" or entry.mode == "120000" for entry in tree):
            raise ValueError(
                "Repository contains symlinks or submodules; "
                "push a source folder with the CLI"
            )
        entries = [
            entry
            for entry in tree
            if entry.kind == "blob" and entry.mode in {"100644", "100755"}
        ]
        if (
            len(entries) > MAX_FILES
            or sum(entry.size for entry in entries) > MAX_UNPACKED
        ):
            raise ValueError(
                "Repository exceeds the harness package limit; "
                "push a selected folder with the CLI"
            )
        # Review finding (bound imports or parser submission) does not hold: STA-892
        # removed the import slot and STA-489 left ARCHIVE_READERS unbounded (see its
        # note), as no dated incident backs either limit (Code rule 12).
        files = await source_stream(
            unpack_repository, github.archive(token, repository.full_name, revision)
        )
        expected = {entry.path: entry for entry in entries}
        if set(files) != set(expected):
            raise ValueError("Repository archive differs from its commit tree")
        for path, content in files.items():
            entry = expected[path]
            if len(content) != entry.size:
                raise ValueError(
                    "Repository blob length differs from its declared size"
                )
            if (path in files.executables) != (entry.mode == "100755"):
                raise ValueError("Repository archive mode differs from its commit tree")
        return await ingest(
            session,
            storage,
            principal.user_id,
            files,
            source=source,
            repository=repository,
            revision=revision,
            platform_key_prefix=services.settings.identity.api_key_prefix,
            settings=settings,
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except SourceUnavailable as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        # UnicodeEncodeError is a ValueError, including non-UTF-8 archive filenames.
        raise HTTPException(422, str(exc)) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(
            502, "Repository import failed; retry after checking GitHub access"
        ) from exc
