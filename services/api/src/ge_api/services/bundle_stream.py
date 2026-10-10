"""A `.tar.gz` upload stored file by file as it streams in, with no spool or unpack:
a worker thread reads it in `r|gz` mode and stores each member at its address."""

from __future__ import annotations

import asyncio
import io
import queue
import re
import tarfile
from collections.abc import AsyncIterator, Awaitable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import IO, Any, TypeVar

from ge_api.services.authoring import MAX_TREE_ENTRIES
from ge_core.bundle import MAX_BUNDLE_DECOMPRESSED_BYTES, MAX_BUNDLE_ENTRIES
from ge_core.layer_manifest import (
    CONTENT_TYPE,
    EXECUTABLE_MODE,
    REGULAR_MODE,
    LayerEntry,
    LayerManifestError,
    encode_layer_manifest,
)
from ge_core.ports.storage import ObjectStorage, StoredObject
from ge_core.secret_scan import LeakScan, platform_key
from ge_core.storage_stream import SMALL_OBJECT_BYTES, read_exactly

#: tarfile reads a PAX or GNU long-name header whole; real ones hold a path or two.
MAX_TAR_HEADER_BYTES = 1024 * 1024
#: A member path's longest length, Linux's PATH_MAX; its parents cost its square.
MAX_MEMBER_PATH_BYTES = 4096
#: Queued body chunks between the request and the tar reader.
_QUEUE_CHUNKS = 2
#: Archive readers run here, never on the default pool their storage calls need.
_READERS = ThreadPoolExecutor(max_workers=8, thread_name_prefix="bundle-upload")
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
    #: Rooted paths whose bytes looked like a credential as they streamed past.
    leaks: frozenset[str] = frozenset()


@dataclass
class _Collected:
    """The entries stored so far and the bytes they unpacked to."""

    entries: dict[str, LayerEntry] = field(default_factory=dict)
    #: Every member read, a repeated path included: each one costs a storage write.
    members: int = 0
    unpacked: int = 0
    #: Every path the written tree will list, its folders included, as members arrive.
    listed: set[str] = field(default_factory=set)
    #: Member paths whose bytes looked like a credential, when the upload is scanned.
    leaks: set[str] = field(default_factory=set)


class _QueueReader(io.RawIOBase):
    """A forward-only file over chunks put on a queue; `_END` ends it."""

    def __init__(self, chunks: queue.Queue[Any]) -> None:
        """Read the chunks put on *chunks*."""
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


class _StoreFailed(Exception):
    """A storage call failed; its cause propagates as itself, not as a refusal."""


class _ArchiveReader(io.RawIOBase):
    """A member's bytes; a failure to read them is the archive's, so a refusal."""

    def __init__(self, member: IO[bytes], scan: LeakScan | None = None) -> None:
        """Read through *member*, an extracted tar member, feeding *scan* if any."""
        super().__init__()
        self._member = member
        self._scan = scan

    def readable(self) -> bool:
        """This reader only reads."""
        return True

    def readinto(self, target: bytearray | memoryview) -> int:  # type: ignore[override]
        """Fill *target* from the member; a gzip or tar fault is `UploadRefused`."""
        try:
            data = self._member.read(len(target))
        except (tarfile.TarError, EOFError, OSError) as exc:
            raise UploadRefused(f"upload is not a readable .tar.gz: {exc}") from exc
        if self._scan is not None:
            self._scan.feed(data)
        target[: len(data)] = data
        return len(data)


_EXTENDED_HEADERS = (
    tarfile.GNUTYPE_LONGNAME,
    tarfile.GNUTYPE_LONGLINK,
    tarfile.XHDTYPE,
    tarfile.XGLTYPE,
    tarfile.SOLARIS_XHDTYPE,
)


#: Headers one member may carry (a PAX record and a GNU long name or link, in practice).
MAX_TAR_HEADER_CHAIN = 8


@dataclass
class _HeaderBudget:
    """Extended-header bytes read so far: global ones for the whole stream, local
    ones since the last member, since tarfile holds both in memory."""

    global_bytes: int = 0
    local_bytes: int = 0
    local_count: int = 0


class _BoundedTarInfo(tarfile.TarInfo):
    """A tar header that refuses extended headers past the caps before reading them."""

    def _proc_member(self, tarfile_: tarfile.TarFile) -> tarfile.TarInfo:
        """Charge an extended header to its budget, then parse as tarfile does."""
        budget = tarfile_.__dict__.setdefault("_ge_header_budget", _HeaderBudget())
        cost = tarfile.BLOCKSIZE + self.size
        if self.type == tarfile.XGLTYPE:
            budget.global_bytes += cost
            over = budget.global_bytes > MAX_TAR_HEADER_BYTES
        elif self.type in _EXTENDED_HEADERS:
            budget.local_bytes += cost
            budget.local_count += 1
            over = (
                budget.local_bytes > MAX_TAR_HEADER_BYTES
                or budget.local_count > MAX_TAR_HEADER_CHAIN
            )
        else:
            budget.local_bytes = budget.local_count = 0
            over = False
        if over:
            raise UploadRefused(
                f"bundle's tar headers pass {MAX_TAR_HEADER_BYTES} bytes; refused"
            )
        return super()._proc_member(tarfile_)  # type: ignore[misc]


def _count_folders(collected: _Collected, path: str) -> None:
    """Add *path* and its folders to the tree count, refusing a path or tree the
    reader could not hold, before any parent is built."""
    if len(path.encode()) > MAX_MEMBER_PATH_BYTES:
        raise UploadRefused(f"bundle member path is too long: {path[:80]!r}...")
    while path and path not in collected.listed:
        collected.listed.add(path)
        path = path.rpartition("/")[0]
    if len(collected.listed) > MAX_TREE_ENTRIES:
        raise UploadRefused(
            f"bundle lists more than {MAX_TREE_ENTRIES} entries with its folders"
        )


def _member_path(name: str) -> str | None:
    """The member's canonical relative path, None for the archive root itself."""
    raw = name.removeprefix("./").rstrip("/")
    if raw in ("", "."):
        return None
    try:
        raw.encode()
    except UnicodeEncodeError:
        raise UploadRefused(f"bundle member name is not UTF-8: {name!r}") from None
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
    max_entries: int,
    platform: re.Pattern[str] | None,
) -> _Collected:
    """Read the archive stream and store every regular member (worker thread),
    noting each one whose bytes look like a credential when *platform* is set."""

    def wait(coroutine: Awaitable[_T]) -> _T:
        """Run a storage call on the loop; a failure there is the store's."""
        try:
            return asyncio.run_coroutine_threadsafe(coroutine, loop).result()  # type: ignore[arg-type]
        except UploadRefused:
            raise
        except Exception as exc:
            raise _StoreFailed from exc

    collected = _Collected()
    try:
        with tarfile.open(
            fileobj=body, mode="r|gz", tarinfo=_BoundedTarInfo
        ) as archive:
            for member in archive:
                if collected.members >= max_entries:
                    raise UploadRefused(f"bundle has more than {max_entries} entries")
                collected.members += 1
                path = _member_path(member.name)
                if path is None:
                    if not member.isdir():
                        raise UploadRefused("bundle has a file at its archive root")
                    continue
                _count_folders(collected, path)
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
                extracted = archive.extractfile(member)
                assert extracted is not None
                scan = None if platform is None else LeakScan(path, platform)
                source = io.BufferedReader(_ArchiveReader(extracted, scan))
                if member.size <= SMALL_OBJECT_BYTES:
                    stored = wait(storage.put_bytes(read_exactly(source, member.size)))
                else:
                    stored = wait(storage.put_stream(source, size=member.size))
                if scan is not None and scan.close():
                    collected.leaks.add(path)
                mode = EXECUTABLE_MODE if member.mode & 0o111 else REGULAR_MODE
                collected.entries[path] = LayerEntry(
                    path, stored.digest, member.size, mode=mode
                )
    except _StoreFailed as failed:
        raise failed.__cause__ from None  # type: ignore[misc]
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise UploadRefused(f"upload is not a readable .tar.gz: {exc}") from exc
    return collected


def _bundle_prefix(entries: dict[str, LayerEntry], entry_file: str) -> str:
    """`_uploaded_bundle_root`'s rule over entries: *entry_file* at the top, else
    exactly one non-hidden top-level directory."""
    top = entries.get(entry_file)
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
    raise UploadRefused(f"bundle has no {entry_file} at its root")


def _rooted(
    entries: dict[str, LayerEntry], entry_file: str | None
) -> tuple[LayerEntry, ...]:
    """Entries under the bundle root, re-rooted, with every parent directory
    present, as the written tree would list them; no entry file keeps the root."""
    prefix = "" if entry_file is None else _bundle_prefix(entries, entry_file)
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
    top = None if entry_file is None else rooted.get(entry_file)
    if entry_file is not None and (top is None or top.directory):
        raise UploadRefused(f"bundle has no {entry_file} at its root")
    return tuple(sorted(rooted.values(), key=lambda entry: entry.path))


async def store_streamed_bundle(
    storage: ObjectStorage,
    body: AsyncIterator[bytes],
    *,
    max_unpacked: int = MAX_BUNDLE_DECOMPRESSED_BYTES,
    max_entries: int = MAX_BUNDLE_ENTRIES,
    entry_file: str | None = "task.toml",
    key_prefix: str | None = None,
) -> StreamedBundle:
    """Store a `.tar.gz` arriving as *body* chunks, rooted where *entry_file* sits
    (None keeps the archive's own root); a *key_prefix* scans each file's bytes."""
    platform = None if key_prefix is None else platform_key(key_prefix)
    chunks: queue.Queue[Any] = queue.Queue(maxsize=_QUEUE_CHUNKS)
    reader = io.BufferedReader(_QueueReader(chunks), buffer_size=1024 * 1024)
    loop = asyncio.get_running_loop()
    consumer = asyncio.ensure_future(
        loop.run_in_executor(
            _READERS,
            _consume,
            reader,
            storage,
            loop,
            max_unpacked,
            max_entries,
            platform,
        )
    )

    async def put(item: object) -> None:
        """Queue *item* for the reader, waiting while the queue is full."""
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
        entries = _rooted(collected.entries, entry_file)
        prefix = (
            "" if entry_file is None else _bundle_prefix(collected.entries, entry_file)
        )
        manifest = await storage.put_bytes(
            encode_layer_manifest(list(entries)), content_type=CONTENT_TYPE
        )
    except LayerManifestError as exc:
        raise UploadRefused(str(exc)) from exc
    leaks = frozenset(
        path.removeprefix(prefix) for path in collected.leaks if path.startswith(prefix)
    )
    return StreamedBundle(manifest, entries, collected.unpacked, leaks)
