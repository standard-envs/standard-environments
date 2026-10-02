"""A `.tar.gz` upload stored file by file as it streams in: no spool, no unpack.

The request body feeds a bounded queue; a worker thread reads it through
`tarfile` stream mode (`r|gz`, no seeking) and stores each member at its content
address, then the layer manifest is written for the bundle root the archive
names. Memory holds one queued chunk pair and one member chunk at a time.
"""

from __future__ import annotations

import asyncio
import io
import queue
import tarfile
from collections.abc import AsyncIterator, Awaitable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import IO, Any, TypeVar

from ge_core.layer_manifest import (
    CONTENT_TYPE,
    EXECUTABLE_MODE,
    REGULAR_MODE,
    LayerEntry,
    LayerManifestError,
    encode_layer_manifest,
)
from ge_core.ports.storage import ObjectStorage, StoredObject
from ge_core.storage_stream import SMALL_OBJECT_BYTES, read_exactly

#: The most an upload may unpack to; a gzip bomb stops here (principal, 2026-10-01).
MAX_BUNDLE_DECOMPRESSED_BYTES = 2 * 1024**3
#: Queued body chunks between the request and the tar reader.
_QUEUE_CHUNKS = 2
_END = object()

_T = TypeVar("_T")


class UploadRefused(ValueError):
    """The upload is not a storable task bundle; the message names why."""


@dataclass
class StreamedBundle:
    """What a streamed upload stored: its manifest and the bytes it unpacked."""

    manifest: StoredObject
    entries: tuple[LayerEntry, ...]
    unpacked_bytes: int


@dataclass
class _Collected:
    entries: dict[str, LayerEntry] = field(default_factory=dict)
    unpacked: int = 0


class _QueueReader(io.RawIOBase):
    """A forward-only file over chunks put on a queue; `_END` ends it."""

    def __init__(self, chunks: queue.Queue[Any]) -> None:
        super().__init__()
        self._chunks = chunks
        self._buffer = b""
        self._ended = False

    def readable(self) -> bool:
        """This reader only reads."""
        return True

    def readinto(self, target: bytearray | memoryview) -> int:  # type: ignore[override]
        """Fill *target* from the next queued chunk; 0 at end of upload."""
        while not self._buffer and not self._ended:
            item = self._chunks.get()
            if item is _END:
                self._ended = True
            else:
                self._buffer = item
        count = min(len(target), len(self._buffer))
        target[:count] = self._buffer[:count]
        self._buffer = self._buffer[count:]
        return count


def _member_path(name: str) -> str | None:
    """The member's canonical relative path, None for the archive root itself."""
    raw = name.removeprefix("./").rstrip("/")
    if raw in ("", "."):
        return None
    path = PurePosixPath(raw)
    if (
        "\\" in raw
        or path.is_absolute()
        or path.as_posix() != raw
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise UploadRefused(f"bundle member has an unsafe path: {name!r}")
    return raw


def _consume(
    body: IO[bytes],
    storage: ObjectStorage,
    loop: asyncio.AbstractEventLoop,
    max_unpacked: int,
) -> _Collected:
    """Read the archive stream and store every regular member (worker thread)."""

    def wait(coroutine: Awaitable[_T]) -> _T:
        return asyncio.run_coroutine_threadsafe(coroutine, loop).result()  # type: ignore[arg-type]

    collected = _Collected()
    try:
        with tarfile.open(fileobj=body, mode="r|gz") as archive:
            for member in archive:
                path = _member_path(member.name)
                if path is None:
                    continue
                if member.isdir():
                    collected.entries[path] = LayerEntry(path, directory=True)
                    continue
                if not member.isreg():
                    kind = (
                        "link" if member.issym() or member.islnk() else "special file"
                    )
                    raise UploadRefused(f"bundle contains a {kind}: {path}")
                collected.unpacked += member.size
                if collected.unpacked > max_unpacked:
                    raise UploadRefused(
                        f"bundle unpacks past {max_unpacked} bytes; refused"
                    )
                source = archive.extractfile(member)
                assert source is not None
                if member.size <= SMALL_OBJECT_BYTES:
                    stored = wait(storage.put_bytes(read_exactly(source, member.size)))
                else:
                    stored = wait(storage.put_stream(source, size=member.size))
                mode = EXECUTABLE_MODE if member.mode & 0o111 else REGULAR_MODE
                collected.entries[path] = LayerEntry(
                    path, stored.digest, member.size, mode=mode
                )
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise UploadRefused(f"upload is not a readable .tar.gz: {exc}") from exc
    return collected


def _bundle_prefix(entries: dict[str, LayerEntry]) -> str:
    """`_uploaded_bundle_root`'s rule over entries: `task.toml` at the top, else
    exactly one non-hidden top-level directory."""
    top = entries.get("task.toml")
    if top is not None and not top.directory:
        return ""
    visible = sorted(
        {path.split("/", 1)[0] for path in entries} - {""},
    )
    visible = [name for name in visible if not name.startswith(".")]
    if len(visible) == 1:
        named = entries.get(visible[0])
        if named is None or named.directory:
            return f"{visible[0]}/"
    raise UploadRefused("bundle has no task.toml at its root")


def _rooted(entries: dict[str, LayerEntry]) -> tuple[LayerEntry, ...]:
    """Entries under the bundle root, re-rooted, with every parent directory
    present, as the written tree would list them."""
    prefix = _bundle_prefix(entries)
    rooted: dict[str, LayerEntry] = {}
    for path, entry in entries.items():
        if not path.startswith(prefix) or path == prefix.rstrip("/"):
            continue
        relative = path.removeprefix(prefix)
        rooted[relative] = LayerEntry(
            relative, entry.digest, entry.size, entry.directory, entry.mode
        )
        for parent in list(PurePosixPath(relative).parents)[:-1]:
            rooted.setdefault(
                parent.as_posix(), LayerEntry(parent.as_posix(), directory=True)
            )
    task = rooted.get("task.toml")
    if task is None or task.directory:
        raise UploadRefused("bundle has no task.toml at its root")
    return tuple(sorted(rooted.values(), key=lambda entry: entry.path))


async def store_streamed_bundle(
    storage: ObjectStorage,
    body: AsyncIterator[bytes],
    *,
    max_unpacked: int = MAX_BUNDLE_DECOMPRESSED_BYTES,
) -> StreamedBundle:
    """Store a `.tar.gz` arriving as *body* chunks; return its layer manifest."""
    chunks: queue.Queue[Any] = queue.Queue(maxsize=_QUEUE_CHUNKS)
    reader = io.BufferedReader(_QueueReader(chunks), buffer_size=1024 * 1024)
    loop = asyncio.get_running_loop()
    consumer = asyncio.ensure_future(
        asyncio.to_thread(_consume, reader, storage, loop, max_unpacked)
    )

    async def put(item: object) -> None:
        while True:
            try:
                chunks.put_nowait(item)
                return
            except queue.Full:
                if consumer.done():
                    return
                await asyncio.sleep(0.005)

    try:
        async for chunk in body:
            if consumer.done():
                break
            if chunk:
                await put(chunk)
    except BaseException:
        # The reader thread must end before the refusal leaves this call.
        await put(_END)
        with suppress(BaseException):
            await consumer
        raise
    await put(_END)
    collected = await consumer
    try:
        entries = _rooted(collected.entries)
        manifest = await storage.put_bytes(
            encode_layer_manifest(list(entries)), content_type=CONTENT_TYPE
        )
    except LayerManifestError as exc:
        raise UploadRefused(str(exc)) from exc
    return StreamedBundle(manifest, entries, collected.unpacked)
