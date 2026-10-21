"""Repository git blobs kept in CAS: read from GitHub once, then from the CAS copy."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncGenerator, Iterable
from contextlib import aclosing
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import RepoBlobObject
from ge_api.services.authoring import MAX_FILE_BYTES
from ge_api.services.prompt_discovery import BlobTooLarge, WorkspaceRefused
from ge_core.github_app import GithubApp, GithubFileMissing, TreeEntry
from ge_core.ports.storage import ObjectStorage, StoredObject
from ge_core.storage_stream import stored_chunks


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
            RepoBlobObject.blob_sha.in_(wanted),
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


async def keep_blob(
    session: AsyncSession,
    storage: ObjectStorage,
    source_id: UUID,
    sha: str,
    data: bytes,
) -> StoredObject:
    """Put verified *data* in CAS and record it for *sha*; a concurrent copy wins."""
    stored = await storage.put_bytes(data)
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
    return stored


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
