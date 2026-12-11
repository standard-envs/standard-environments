"""Repository git blobs kept in CAS: read from GitHub once, then from the CAS copy."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncGenerator, AsyncIterator, Iterable
from contextlib import aclosing
from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import text_array
from ge_api.db.tables import RepoBlobObject
from ge_api.services.authoring import MAX_FILE_BYTES
from ge_api.services.bundle_stream import stream_into
from ge_api.services.prompt_discovery import BlobTooLarge, WorkspaceRefused
from ge_cli_core.secret_scan import LeakScan
from ge_core.github_app import GithubApp, GithubFileMissing, TreeEntry
from ge_core.ports.storage import ObjectStorage, StoredObject
from ge_core.storage_stream import (
    SMALL_OBJECT_BYTES,
    CorruptObject,
    run_blocking,
    stored_chunks,
)


def blob_sha(data: bytes) -> str:
    """Git's object id for a blob holding *data*."""
    header = b"blob %d\0" % len(data)
    return hashlib.sha1(header + data, usedforsecurity=False).hexdigest()


async def kept_blobs(
    session: AsyncSession, source_id: UUID, shas: Iterable[str]
) -> dict[str, StoredObject]:
    """The CAS copies already kept for *shas* of this source, by blob sha."""
    wanted = set(shas)
    if not wanted:
        return {}
    rows = await session.scalars(
        sa.select(RepoBlobObject).where(
            RepoBlobObject.source_id == source_id,
            RepoBlobObject.blob_sha == sa.any_(text_array(wanted)),
        )
    )
    return {
        row.blob_sha: StoredObject(digest=row.digest, size_bytes=row.size_bytes)
        for row in rows
    }


async def fetch_verified_blob(
    github: GithubApp, token: str, full_name: str, sha: str
) -> bytes:
    """Blob *sha* from GitHub; refused past the prompt cap or when its hash differs."""
    data = bytearray()
    try:
        async with aclosing(github.blob(token, full_name, sha)) as chunks:
            async for chunk in chunks:
                if len(data) + len(chunk) > MAX_FILE_BYTES:
                    raise BlobTooLarge(f"blob {sha} exceeds {MAX_FILE_BYTES} bytes")
                data.extend(chunk)
    except GithubFileMissing as exc:
        raise WorkspaceRefused(f"GitHub no longer has blob {sha}") from exc
    if blob_sha(bytes(data)) != sha:
        raise WorkspaceRefused(f"GitHub returned other bytes for blob {sha}")
    return bytes(data)


async def record_blob(
    session: AsyncSession, source_id: UUID, sha: str, stored: StoredObject
) -> None:
    """Record *stored* as blob *sha*'s CAS copy; a concurrent record wins. Callers
    check first that the stored bytes hash to *sha*, so every row is a verified copy."""
    await session.execute(
        pg_insert(RepoBlobObject)
        .values(
            source_id=source_id,
            blob_sha=sha,
            digest=stored.digest,
            size_bytes=stored.size_bytes,
        )
        .on_conflict_do_nothing()
    )


async def keep_blob(
    session: AsyncSession,
    storage: ObjectStorage,
    source_id: UUID,
    sha: str,
    data: bytes,
) -> StoredObject:
    """Put verified *data* in CAS and record it for *sha*; a concurrent copy wins."""
    stored = await storage.put_bytes(data)
    await record_blob(session, source_id, sha, stored)
    return stored


@dataclass(frozen=True, slots=True)
class CopiedBlob:
    """A GitHub blob copied into CAS: its copy, whether the bytes hash to its sha, and
    whether its scan found a credential (None when it was not scanned)."""

    stored: StoredObject
    verified: bool
    flagged: bool | None


async def copy_blob(
    storage: ObjectStorage,
    github: GithubApp,
    token: str,
    full_name: str,
    entry: TreeEntry,
    scan: LeakScan | None = None,
) -> CopiedBlob:
    """Stream blob *entry* from GitHub into CAS, held whole only up to a small object,
    hashing it as git does and scanning it as it passes; ValueError on wrong length."""
    wrong_length = f"{entry.path} is not the {entry.size} bytes its tree says"
    hasher = hashlib.sha1(b"blob %d\0" % entry.size, usedforsecurity=False)
    seen = 0

    async def chunks() -> AsyncIterator[bytes]:
        """The blob's bytes, hashed and scanned as they pass."""
        nonlocal seen
        async with aclosing(github.blob(token, full_name, entry.sha)) as body:
            async for chunk in body:
                seen += len(chunk)
                if seen > entry.size:
                    raise ValueError(wrong_length)
                hasher.update(chunk)
                if scan is not None:
                    await run_blocking(scan.feed, chunk)
                yield chunk

    if entry.size <= SMALL_OBJECT_BYTES:
        data = bytearray()
        # Review note (PR 1288): every early exit starts inside `chunks()` (the length
        # check, a read or scan error, a cancel at its awaits), so its `aclosing` frees
        # GitHub's response before the error leaves; this loop body only appends.
        async for chunk in chunks():
            data += chunk
        if seen != entry.size:
            raise ValueError(wrong_length)
        stored = await storage.put_bytes(bytes(data))
    else:
        try:
            stored = await stream_into(
                lambda reader: storage.put_stream(reader, size=entry.size), chunks()
            )
        except CorruptObject as exc:
            raise ValueError(wrong_length) from exc
    flagged = None if scan is None else await run_blocking(scan.close)
    return CopiedBlob(stored, hasher.hexdigest() == entry.sha, flagged)


async def committed_blob(
    session: AsyncSession,
    storage: ObjectStorage,
    github: GithubApp,
    token: str,
    full_name: str,
    source_id: UUID,
    entry: TreeEntry,
) -> AsyncGenerator[bytes]:
    """A committed file's bytes from its CAS copy, copying it there on first read."""
    kept = (await kept_blobs(session, source_id, [entry.sha])).get(entry.sha)
    if kept is not None:
        return stored_chunks(storage, kept.digest, kept.size_bytes)
    if entry.size > MAX_FILE_BYTES:
        return github.blob(token, full_name, entry.sha)
    # Review note: a first read copies under the read's shared locks, as the access
    # check does: reads never wait on each other; a writer waits for fetches in flight.
    # Two cold reads of one blob may both fetch it; ON CONFLICT keeps one row, which
    # costs less than a per-blob lock (fetching first would need the tree entry first).
    data = await fetch_verified_blob(github, token, full_name, entry.sha)
    stored = await keep_blob(session, storage, source_id, entry.sha, data)
    return stored_chunks(storage, stored.digest, stored.size_bytes)
