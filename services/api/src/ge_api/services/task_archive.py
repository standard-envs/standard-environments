"""Prepare and stream an authorized task version's archive from CAS."""

from __future__ import annotations

import tarfile
from collections.abc import Generator, Iterator
from uuid import UUID

import anyio
from starlette.concurrency import run_in_threadpool
from starlette.types import Receive, Scope, Send

from ge_api.services.task_storage import task_storage_reachable
from ge_api.services.task_tree import TaskTreeUnavailable
from ge_api.services.transfer_metering import MeteredStreamingResponse, TransferMeta
from ge_core.layer_manifest import (
    EXECUTABLE_MODE,
    LayerEntry,
    LayerManifestError,
    decode_layer_manifest,
    read_layer_manifest,
)
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import STREAM_CHUNK_BYTES, CorruptObject, TooLarge
from ge_core.tar_stream import tar_gz

ARCHIVE_MEDIA_TYPE = "application/gzip"


class TaskArchiveResponse(MeteredStreamingResponse):
    """A private gzip attachment with a reader closed on disconnect."""

    def __init__(
        self, task_id: UUID, chunks: Generator[bytes], transfer: TransferMeta
    ) -> None:
        """Serve the exact version as a download and retain its closeable body."""
        self._chunks = chunks
        super().__init__(
            chunks,
            transfer=transfer,
            media_type=ARCHIVE_MEDIA_TYPE,
            headers={
                "Content-Disposition": f'attachment; filename="task-{task_id}.tar.gz"',
                "Cache-Control": "private, no-store",
            },
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Close a suspended body if the connection drops or a read fails."""
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await run_in_threadpool(self._chunks.close)


def _blob_chunks(storage: ObjectStorage, digest: str, size: int) -> Generator[bytes]:
    """Read through verified EOF before yielding the final bytes."""
    with storage.open_reader(digest, expected_size=size) as reader:
        remaining = size
        while chunk := reader.read(STREAM_CHUNK_BYTES):
            remaining -= len(chunk)
            if remaining < 0:
                raise CorruptObject(f"object is larger than recorded for {digest}")
            if remaining == 0:
                if reader.read(1):
                    raise CorruptObject(f"object is larger than recorded for {digest}")
                yield chunk
                return
            yield chunk


def _empty() -> Generator[bytes]:
    """Provide an empty body for a directory member."""
    yield from ()


def _layer_members(
    storage: ObjectStorage, entries: tuple[LayerEntry, ...]
) -> Iterator[tuple[tarfile.TarInfo, Generator[bytes]]]:
    """Give each root-relative member a portable tar header and lazy body."""
    for entry in entries:
        if entry.path == ".":
            continue
        info = tarfile.TarInfo(entry.path)
        if entry.directory:
            info.type = tarfile.DIRTYPE
            info.mode = EXECUTABLE_MODE
            yield info, _empty()
        else:
            assert entry.digest is not None and entry.size is not None
            assert entry.mode is not None
            info.size = entry.size
            info.mode = entry.mode
            yield info, _blob_chunks(storage, entry.digest, entry.size)


def _archive_entries(raw: bytes) -> tuple[LayerEntry, ...]:
    """Validate canonical manifest entries and ensure their names fit tar headers."""
    entries = decode_layer_manifest(raw)
    if any(
        "\0" in entry.path or (entry.path == "." and not entry.directory)
        for entry in entries
    ):
        raise LayerManifestError("invalid task archive member name")
    return entries


async def task_archive_chunks(storage: ObjectStorage, digest: str) -> Generator[bytes]:
    """Resolve the archive before headers and defer its member reads to the body."""
    try:
        with task_storage_reachable(storage):
            if await storage.get_prefix(digest, 2) == b"\x1f\x8b":
                size = await storage.stat(digest)
                return _blob_chunks(storage, digest, size)
            raw = await read_layer_manifest(storage, digest)
        entries = await run_in_threadpool(_archive_entries, raw)
    except (FileNotFoundError, LayerManifestError, CorruptObject, TooLarge) as exc:
        raise TaskTreeUnavailable("task archive is unavailable") from exc
    # PR 3851 review covered the per-request gzip cost. ADR-0028 specifies on-demand
    # streaming here, and Code rule 12 requires a dated incident for an admission cap.
    return tar_gz(_layer_members(storage, entries))
