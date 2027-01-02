"""The MCP server catalogue: every signed-in user reads it; an admin pushes a server."""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from ge_api.db.tables import McpCatalogServer, McpCatalogVersion
from ge_api.deps import Admin, CoreServices, CurrentUser, DbSession, Storage
from ge_api.routers.source_responses import (
    ARCHIVE_BODY,
    FILE_BODY,
    archive_response,
    file_response,
    meter_source_file,
)
from ge_api.services.harness_sources import SourceTree
from ge_api.services.harness_versions import (
    StoredArchive,
    archive_bytes,
    version_files,
)
from ge_api.services.harness_workers import source_stream
from ge_api.services.local_transfer import LocalTransfer, paid_download
from ge_api.services.mcp_catalog import (
    README,
    CatalogEntry,
    ingest_server,
    shallowest,
)
from ge_cli_core.harness_package import archive_digest, unpack

router = APIRouter(prefix="/mcp-catalog", tags=["mcp-catalog"])


class McpServerRead(BaseModel):
    """One catalogue server, as the list and the detail return it."""

    model_config = ConfigDict(from_attributes=True)
    slug: str
    name: str
    group: str = Field(validation_alias="group_name")
    language: str
    transport: str
    upstream: str | None
    version_or_pin: str | None
    tool_count: int | None
    #: Null means the index does not know.
    needs_credentials: bool | None
    description: str | None
    tool_names: list[str]
    license: str | None
    digest: str
    updated_at: datetime


async def _server(session: DbSession, slug: str) -> McpCatalogServer:
    """The catalogue row for *slug*, or 404."""
    row = await session.get(McpCatalogServer, slug)
    if row is None:
        raise HTTPException(404, "MCP server not found")
    return row


async def _archive(
    session: DbSession, row: McpCatalogServer, revision: str | None
) -> StoredArchive:
    """The current archive, or the held one *revision* names, or 404."""
    if revision is None:
        return row
    missing = HTTPException(404, "MCP server revision not found")
    try:
        digest = archive_digest(revision)
    except ValueError as exc:
        raise missing from exc
    if digest == row.digest:
        return row
    held = await session.get(McpCatalogVersion, (row.slug, digest))
    if held is None:
        raise missing
    return held


@router.get("", response_model=list[McpServerRead])
async def mcp_servers(
    _principal: CurrentUser, session: DbSession
) -> list[McpCatalogServer]:
    """Every catalogue server, ordered by slug."""
    return list(
        await session.scalars(
            sa.select(McpCatalogServer).order_by(McpCatalogServer.slug)
        )
    )


@router.get("/{slug}", response_model=McpServerRead)
async def mcp_server(
    _principal: CurrentUser, session: DbSession, slug: str
) -> McpCatalogServer:
    """One catalogue server."""
    return await _server(session, slug)


@router.get("/{slug}/tree", response_model=SourceTree)
async def mcp_tree(
    _principal: CurrentUser, session: DbSession, storage: Storage, slug: str
) -> SourceTree:
    """The current source's files, for the browser the harness pages use."""
    row = await _server(session, slug)
    await session.commit()
    files = await version_files(storage, row)
    readme = shallowest(files, README)
    return SourceTree(
        kind="mcp",
        repository=row.slug,
        revision=row.digest,
        paths=sorted(files),
        entrypoints=[readme] if readme else [],
        view="original",
        sizes={path: len(content) for path, content in files.items()},
    )


@router.get(
    "/{slug}/file",
    response_class=Response,
    responses=FILE_BODY,
)
async def mcp_file(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    slug: str,
    path: str,
    revision: str | None = None,
    raw: bool = False,
) -> Response:
    """Preview or download one file of the current source, or of a *revision* the
    server held before, so a saved link keeps reading the bytes it named."""
    archive = await _archive(session, await _server(session, slug), revision)
    await session.commit()
    response = file_response(await version_files(storage, archive), path, raw)
    if raw:
        return await meter_source_file(
            response, session, principal.user_id, LocalTransfer.MCP_PULL, slug
        )
    return response


@router.get(
    "/{slug}/archive",
    response_class=Response,
    responses=ARCHIVE_BODY,
)
async def mcp_archive(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    slug: str,
    request: Request,
    revision: str | None = None,
) -> Response:
    """Download the current source archive, or a *revision* the server held."""
    row = await _server(session, slug)
    archive = await _archive(session, row, revision)
    transfer = (
        None
        if request.method == "HEAD"
        else await paid_download(
            session, principal.user_id, LocalTransfer.MCP_PULL, slug
        )
    )
    await session.close()
    return archive_response(
        await archive_bytes(storage, archive), f"{slug}.tar.gz", transfer
    )


@router.head("/{slug}/archive", response_class=Response)
async def mcp_archive_head(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    slug: str,
    request: Request,
    revision: str | None = None,
) -> Response:
    """The download's checks and headers without its body."""
    return await mcp_archive(principal, session, storage, slug, request, revision)


@router.post(
    "/servers",
    response_model=McpServerRead,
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
async def push_mcp_server(
    principal: Admin,
    session: DbSession,
    storage: Storage,
    request: Request,
    services: CoreServices,
    name: str = Query(min_length=1),
    group: str = Query(min_length=1),
    language: str = Query(min_length=1),
    transport: str = Query(min_length=1),
    upstream: str | None = None,
    version_or_pin: str | None = None,
    tool_count: int | None = Query(default=None, ge=0),
    needs_credentials: bool | None = None,
) -> McpCatalogServer:
    """Store one server's gzip source archive through the sync's own ingest."""
    entry = CatalogEntry(
        name=name,
        group=group,
        language=language,
        transport=transport,
        upstream=upstream,
        version_or_pin=version_or_pin,
        tool_count=tool_count,
        needs_credentials=needs_credentials,
    )
    try:
        files = await source_stream(unpack, request.stream())
        await ingest_server(
            session,
            storage,
            entry,
            files,
            platform_key_prefix=services.settings.identity.api_key_prefix,
        )
    except (ValueError, UnicodeError) as exc:
        raise HTTPException(422, str(exc)) from exc
    # The upsert bypassed the identity map, which keeps loaded rows past commit.
    row = await session.get(McpCatalogServer, entry.slug, populate_existing=True)
    assert row is not None
    return row
