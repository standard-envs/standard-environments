"""Harness source browsing and private immutable source versions."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from datetime import datetime
from threading import BoundedSemaphore
from typing import Literal
from urllib.parse import quote
from uuid import UUID

import httpx
import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import RedirectResponse

from ge_api.db.tables import HarnessVersion
from ge_api.deps import ApiConfig, CoreServices, CurrentUser, DbSession, Github, Storage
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
from ge_api.services.harness_versions import ingest, owned, version_files
from ge_api.services.harness_workers import source_thread
from ge_api.services.repo_sources import SourceUnavailable
from ge_core.harness_package import (
    MAX_ARCHIVE,
    MAX_FILES,
    MAX_UNPACKED,
    entrypoint_path,
    pack,
    unpack,
    unpack_repository,
)

# Each archive worker materializes at most 128 MiB; ingress holds at most 32 MiB.
_SOURCE_SLOTS = BoundedSemaphore(2)
_UPLOAD_SLOTS = BoundedSemaphore(2)
_FILE_SLOTS = BoundedSemaphore(2)
_SOURCE_USERS: set[str] = set()
_UPLOAD_USERS: set[str] = set()
_FILE_USERS: set[str] = set()
UPLOAD_BODY_SECONDS = 60


@contextmanager
def _admit(slots: BoundedSemaphore, users: set[str], user_id: str) -> Iterator[None]:
    """Admit one operation per principal without queuing or idle identity state."""
    if user_id in users or not slots.acquire(blocking=False):
        raise HTTPException(
            429, "Source service is busy; retry shortly", headers={"Retry-After": "30"}
        )
    users.add(user_id)
    try:
        yield
    finally:
        users.remove(user_id)
        slots.release()


async def source_slot(principal: CurrentUser) -> AsyncIterator[None]:
    """Bound archive work independently of clients still sending their upload bodies."""
    with _admit(_SOURCE_SLOTS, _SOURCE_USERS, principal.user_id):
        yield


async def public_file_slot(principal: CurrentUser) -> AsyncIterator[None]:
    """Bound package reads and upstream file connections independently of archives."""
    with _admit(_FILE_SLOTS, _FILE_USERS, principal.user_id):
        yield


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
    """Bound body ingress separately, then admit archive work without waiting."""
    with _admit(_UPLOAD_SLOTS, _UPLOAD_USERS, principal.user_id):
        content = bytearray()
        try:
            async with asyncio.timeout(UPLOAD_BODY_SECONDS):
                async for chunk in request.stream():
                    if len(content) + len(chunk) > MAX_ARCHIVE:
                        raise HTTPException(413, "Harness archive exceeds 32 MiB")
                    content.extend(chunk)
        except TimeoutError as exc:
            raise HTTPException(
                408, "Harness upload exceeded the 60 second body deadline"
            ) from exc
        with _admit(_SOURCE_SLOTS, _SOURCE_USERS, principal.user_id):
            try:
                files = await source_thread(unpack, bytes(content))
                return await ingest(
                    session,
                    storage,
                    principal.user_id,
                    files,
                    platform_key_prefix=services.settings.identity.api_key_prefix,
                    settings=settings,
                )
            except (ValueError, UnicodeError) as exc:
                raise HTTPException(422, str(exc)) from exc


@router.get("/versions/{version_id}/archive", dependencies=[Depends(source_slot)])
async def download(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    version_id: UUID,
    settings: ApiConfig,
) -> Response:
    """Download the exact version the caller owns."""
    row = await owned(session, principal.user_id, version_id, settings)

    def read() -> bytes:
        """Verify stored bytes through the object store reader."""
        with storage.open_reader(row.digest, expected_size=row.size_bytes) as handle:
            return handle.read()

    data = await source_thread(read)
    return Response(
        data,
        media_type="application/gzip",
        headers={"Content-Disposition": f'attachment; filename="{row.name}.tar.gz"'},
    )


@router.head("/versions/{version_id}/archive", dependencies=[Depends(source_slot)])
async def download_head(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    version_id: UUID,
    settings: ApiConfig,
) -> Response:
    """Verify private archive access and return GET headers without a response body."""
    response = await download(principal, session, storage, version_id, settings)
    response.body = b""
    return response


@router.get(
    "/{name}/tree", response_model=SourceTree, dependencies=[Depends(source_slot)]
)
async def tree(
    principal: CurrentUser,
    session: DbSession,
    name: str,
    view: Literal["original", "adapter"] = "original",
    refresh: bool = False,
    revision: str | None = None,
) -> SourceTree:
    """Expose source files independently of runtime availability."""
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            return await source_tree(session, client, name, view, refresh, revision)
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


@router.get("/{name}/archive", dependencies=[Depends(source_slot)])
async def source_archive(
    principal: CurrentUser,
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
        archive = await source_thread(pack, contents)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return Response(
        archive,
        media_type="application/gzip",
        headers={"Content-Disposition": f'attachment; filename="{name}-{view}.tar.gz"'},
    )


@router.head("/{name}/archive", dependencies=[Depends(source_slot)])
async def source_archive_head(
    principal: CurrentUser,
    name: str,
    revision: str,
    view: Literal["original", "adapter"] = "original",
) -> Response:
    """Validate the same archive and return its GET headers without a response body."""
    response = await source_archive(principal, name, revision, view)
    response.body = b""
    return response


@router.get("/{name}/file", dependencies=[Depends(public_file_slot)])
async def file(
    principal: CurrentUser,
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
    return Response(
        content,
        media_type="application/octet-stream" if raw else "text/plain",
        headers={
            "X-Content-Type-Options": "nosniff",
            **({"Content-Disposition": "attachment"} if raw else {}),
        },
    )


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
    dependencies=[Depends(source_slot)],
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


@router.get("/versions/{version_id}/file", dependencies=[Depends(source_slot)])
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
    files = await version_files(storage, row)
    if path not in files:
        raise HTTPException(404, "File not found")
    content = files[path]
    if raw:
        filename = quote(path.rsplit("/", 1)[-1], safe="")
        return Response(
            content,
            media_type="application/octet-stream",
            headers={
                "X-Content-Type-Options": "nosniff",
                "Content-Disposition": (
                    f"attachment; filename=\"source\"; filename*=UTF-8''{filename}"
                ),
            },
        )
    if len(content) > 1024 * 1024 or b"\x00" in content:
        raise HTTPException(
            422, "File is binary or exceeds 1 MiB; download the archive"
        )
    try:
        content.decode("utf-8")
    except UnicodeError as exc:
        raise HTTPException(422, "File is not UTF-8; download the archive") from exc
    return Response(
        content, media_type="text/plain", headers={"X-Content-Type-Options": "nosniff"}
    )


class RepositoryImport(BaseModel):
    """A user-selected connected repository and immutable-or-branch reference."""

    source_id: UUID
    ref: str | None = Field(default=None, max_length=1024)


@router.post(
    "/imports",
    response_model=VersionRead,
    status_code=201,
    dependencies=[Depends(source_slot)],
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
    from ge_api.services.repo_sources import authorize_source, load_repo_source

    try:
        source = await load_repo_source(session, principal, body.source_id)
        token = await authorize_source(session, source, github)
        revision = await github.head_commit(
            token, source.full_name, body.ref or source.default_branch
        )
        tree = await github.tree(token, source.full_name, revision)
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
        archive = await github.archive(token, source.full_name, revision, MAX_ARCHIVE)
        files = await source_thread(unpack_repository, archive)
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
