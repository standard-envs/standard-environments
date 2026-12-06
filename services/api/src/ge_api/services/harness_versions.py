"""One ingestion and ownership boundary for every harness source transport."""

from __future__ import annotations

import hashlib
from typing import Any, Protocol
from urllib.parse import quote
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException, Response
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import HarnessVersion, RepoSource
from ge_api.db.tables.harness_library import HarnessReservation
from ge_api.services.harness_quota import lock_owner, reserve
from ge_api.services.harness_workers import source_operation, source_thread
from ge_api.services.repo_sources import (
    SourceUnavailable,
    authorize_source,
    github_app_config,
)
from ge_api.settings import ApiSettings
from ge_core.github_app import GithubApp
from ge_core.harness_package import SourceFiles, manifest, pack, scan_source, unpack
from ge_core.ports.storage import ObjectStorage


async def ingest(
    session: AsyncSession,
    storage: ObjectStorage,
    owner: str,
    files: dict[str, bytes],
    *,
    source: RepoSource | None = None,
    revision: str | None = None,
    platform_key_prefix: str | None = None,
    settings: ApiSettings | None = None,
) -> HarnessVersion:
    """Store source once, then index the exact bytes under the caller's ownership."""
    provenance = f"{source.source_id}:{revision}" if source else "upload"
    metadata = await source_thread(manifest, files)
    await source_thread(scan_source, files, platform_key_prefix=platform_key_prefix)
    archive = await source_thread(pack, files)
    digest = "sha256:" + (await source_thread(hashlib.sha256, archive)).hexdigest()
    existing = await reserve(
        session,
        owner,
        metadata.name,
        digest,
        provenance,
        len(archive),
        settings or ApiSettings(),
    )
    if existing is not None:
        return existing
    stored = await source_operation(
        storage.put_bytes(archive, content_type="application/gzip")
    )
    if stored.digest != digest or stored.size_bytes != len(archive):
        raise ValueError("Stored harness archive differs from reserved content")
    await lock_owner(session, owner)
    await session.execute(
        insert(HarnessVersion)
        .values(
            provenance=provenance,
            owner_id=owner,
            name=metadata.name,
            digest=stored.digest,
            size_bytes=stored.size_bytes,
            parent=metadata.parent,
            entrypoint=metadata.entrypoint,
            requirements=metadata.requirements,
            source_id=source.source_id if source else None,
            upstream_url=f"https://github.com/{source.full_name}" if source else None,
            upstream_revision=revision,
        )
        .on_conflict_do_nothing(
            index_elements=["owner_id", "name", "digest", "provenance"]
        )
    )
    row = await session.scalar(
        sa.select(HarnessVersion).where(
            HarnessVersion.owner_id == owner,
            HarnessVersion.name == metadata.name,
            HarnessVersion.digest == stored.digest,
            HarnessVersion.provenance == provenance,
        )
    )
    assert row is not None
    await session.execute(
        sa.delete(HarnessReservation).where(
            HarnessReservation.owner_id == owner,
            HarnessReservation.name == metadata.name,
            HarnessReservation.digest == digest,
            HarnessReservation.provenance == provenance,
        )
    )
    await session.commit()
    return row


async def owned(
    session: AsyncSession,
    owner: str,
    version_id: UUID,
    settings: ApiSettings,
    *,
    verify_source: bool = True,
) -> HarnessVersion:
    """Check ownership and, by default, live repository permission for content."""
    row = await session.get(HarnessVersion, version_id)
    if row is None or row.owner_id != owner:
        raise HTTPException(404, "Harness version not found")
    if verify_source and row.source_id:
        import httpx

        source = await session.get(RepoSource, row.source_id)
        if source is None:
            raise HTTPException(403, "Source repository is disconnected")
        config = github_app_config(settings)
        if config is None:
            raise HTTPException(503, "GitHub connection is unavailable")
        # These read-only callers retain loaded attributes after commit.
        await session.commit()
        async with httpx.AsyncClient(timeout=30) as client:
            github = GithubApp(config, client)
            try:
                # Do not cache permission: revocation must block the next read.
                # Local ownership alone does not establish current repository access.
                await authorize_source(session, source, github)
                await session.commit()
            except (ValueError, SourceUnavailable, httpx.HTTPError) as exc:
                raise HTTPException(
                    403, "Source repository access could not be confirmed"
                ) from exc
    return row


class StoredArchive(Protocol):
    """A row naming one source archive in CAS by digest and size."""

    @property
    def digest(self) -> str:
        """The archive's `sha256:` digest."""
        ...

    @property
    def size_bytes(self) -> int:
        """The archive's compressed length."""
        ...


_BINARY = {"schema": {"type": "string", "format": "binary"}}
#: OpenAPI success bodies for the source routes, which answer bytes rather than JSON.
ARCHIVE_BODY: dict[int | str, dict[str, Any]] = {
    200: {"content": {"application/gzip": _BINARY}}
}
FILE_BODY: dict[int | str, dict[str, Any]] = {
    200: {
        "content": {
            "text/plain": {"schema": {"type": "string"}},
            "application/octet-stream": _BINARY,
        }
    }
}


async def archive_bytes(storage: ObjectStorage, row: StoredArchive) -> bytes:
    """Read an archive through the store reader, which checks size and digest."""

    def read() -> bytes:
        """The synchronous store reader checks both size and content digest."""
        with storage.open_reader(row.digest, expected_size=row.size_bytes) as handle:
            return handle.read()

    return await source_thread(read)


async def version_files(storage: ObjectStorage, row: StoredArchive) -> SourceFiles:
    """Verify a CAS archive before using its files."""
    data = await archive_bytes(storage, row)
    return await source_thread(unpack, data)


def file_response(files: SourceFiles, path: str, raw: bool) -> Response:
    """One stored file: exact bytes as an attachment, or a UTF-8 text preview."""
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
