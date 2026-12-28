"""A `.tar.gz` upload stored file by file as it streams in, with no spool or unpack:
a worker thread unzips it as it arrives and stores each member at its address."""

from __future__ import annotations

import asyncio
import io
import queue
import sys
import tarfile
import zlib
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from collections.abc import Set as AbstractSet
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import IO, Any, Protocol, TypeVar

from ge_cli_core.bounded_tar import BoundedTarInfo
from ge_core.bundle import (
    MAX_BUNDLE_DECOMPRESSED_BYTES,
    MAX_BUNDLE_ENTRIES,
    MAX_TREE_ENTRIES,
)
from ge_core.layer_manifest import (
    CONTENT_TYPE,
    EXECUTABLE_MODE,
    REGULAR_MODE,
    LayerEntry,
    LayerManifestError,
    encode_layer_manifest,
)
from ge_core.ports.storage import ObjectStorage, StoredObject
from ge_core.storage_stream import (
    SMALL_OBJECT_BYTES,
    STREAM_CHUNK_BYTES,
    CorruptObject,
    read_exactly,
)
from ge_core.thread_work import joined

#: Packed bytes unzipped at a time.
_PACKED_CHUNK = 64 * 1024
#: A member path's longest length, Linux's PATH_MAX; its parents cost its square.
MAX_MEMBER_PATH_BYTES = 4096
#: Queued body chunks between the request and the tar reader.
_QUEUE_CHUNKS = 2
#: Bundle and source readers run here, off the default pool their storage calls need,
#: one per body, as an upload queued for one held GitHub reads running ones needed.
# Review (PR 1278, re-cap readers) does not hold: a 12.5 MiB eval folder peaks near
# 7 MiB per reader, so 100 import activities is ~0.7 GiB of the VM's 5.9 GiB free, and
# a capped pool makes queued folders wait inside their transaction and 15-minute limit.
# A source upload is larger: one 120 MiB tree raised peak RSS by ~360 MiB (STA-489).
ARCHIVE_READERS = ThreadPoolExecutor(
    max_workers=sys.maxsize, thread_name_prefix="archive-reader"
)
#: Small writes overlapping later reads, each holding <= SMALL_OBJECT_BYTES until
#: stored; 6,907 files took 504 s one at a time and 61 s sixteen at once.
SMALL_PUTS_IN_FLIGHT = 16
_END = object()

_T = TypeVar("_T")


class UploadRefused(ValueError):
    """The upload is not a storable task bundle; the message names why."""


class MemberScan(Protocol):
    """A check one member's bytes pass through as they stream; `close` says whether
    it flags the member."""

    def feed(self, chunk: bytes) -> None:
        """See the next bytes of the member."""

    def close(self) -> bool:
        """Whether the member, now read whole, is flagged."""


@dataclass
class StreamedBundle:
    """What a streamed upload stored: its manifest and the bytes it unpacked."""

    manifest: StoredObject
    entries: tuple[LayerEntry, ...]
    unpacked_bytes: int
    #: Rooted paths the caller's member scan flagged as their bytes streamed past.
    flagged: frozenset[str] = frozenset()


@dataclass
class _Collected:
    """The entries stored so far and the bytes they unpacked to."""

    entries: dict[str, LayerEntry] = field(default_factory=dict)
    #: Every member read, a repeated path included: each one costs a storage write.
    members: int = 0
    unpacked: int = 0
    #: Extended-header bytes read: charged to the limit, never reported as size.
    headers: int = 0
    #: Every path the written tree will list, its folders included, as members arrive.
    listed: set[str] = field(default_factory=set)
    #: Member paths the caller's member scan flagged, when it passes one.
    flagged: set[str] = field(default_factory=set)

    def unpack(self, size: int, limit: int, *, header: bool = False) -> None:
        """Count *size* member bytes, or *header* bytes the reported size leaves out,
        refusing the upload once both together pass *limit*."""
        if header:
            self.headers += size
        else:
            self.unpacked += size
        if self.unpacked + self.headers > limit:
            raise UploadRefused(f"bundle unpacks past {limit} bytes; refused")

    def member(self, limit: int) -> None:
        """Count one more member, refusing the upload once past *limit* of them."""
        if self.members >= limit:
            raise UploadRefused(f"bundle has more than {limit} entries")
        self.members += 1


class _QueueReader(io.RawIOBase):
    """A forward-only file over chunks put on a queue; `_END` ends it."""

    def __init__(
        self, chunks: queue.Queue[Any], on_dequeue: Callable[[], None]
    ) -> None:
        """Read *chunks*, calling the thread-safe *on_dequeue* when space opens."""
        super().__init__()
        self._chunks = chunks
        self._on_dequeue = on_dequeue
        self._buffer = b""
        self._ended = False

    def readable(self) -> bool:
        """This reader only reads."""
        return True

    def readinto(self, target: bytearray | memoryview) -> int:  # type: ignore[override]
        """Fill *target* from the next queued chunk; 0 at end of upload."""
        while not self._buffer and not self._ended:
            item = self._chunks.get()
            self._on_dequeue()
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


class _Unzipped(io.RawIOBase):
    """*source* unzipped as it is read, ending where its gzip ends. tarfile's `r|gz` and
    `GzipFile` read on past it, the first keeping in memory all that follows."""

    def __init__(self, source: IO[bytes]) -> None:
        """Read the one gzip member *source* starts with."""
        super().__init__()
        self._source = source
        self._gzip = zlib.decompressobj(16 + zlib.MAX_WBITS)

    def readable(self) -> bool:
        """This reader only reads."""
        return True

    def readinto(self, target: bytearray | memoryview) -> int:  # type: ignore[override]
        """Fill *target* with the next unzipped bytes; 0 once the gzip has ended."""
        while not self._gzip.eof:
            packed = self._gzip.unconsumed_tail or self._source.read(_PACKED_CHUNK)
            if not packed:
                raise EOFError("the gzip stream ends early")
            if data := self._gzip.decompress(packed, len(target)):
                target[: len(data)] = data
                return len(data)
        return 0


class _ArchiveReader(io.RawIOBase):
    """A member's bytes; a failure to read them is the archive's, so a refusal."""

    def __init__(self, member: IO[bytes], scan: MemberScan | None = None) -> None:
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
        except (tarfile.TarError, EOFError, OSError, zlib.error) as exc:
            raise UploadRefused(f"upload is not a readable .tar.gz: {exc}") from exc
        if self._scan is not None:
            self._scan.feed(data)
        target[: len(data)] = data
        return len(data)


class _BoundedTarInfo(BoundedTarInfo):
    """The upload's tar headers, refused as the upload."""

    refusal = UploadRefused
    subject = "bundle"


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


def unsafe_path(raw: str) -> bool:
    """Whether *raw* is anything but a plain relative path in its canonical spelling:
    empty, absolute, holding a backslash or a NUL, or with a `.` or `..` part."""
    path = PurePosixPath(raw)
    return (
        not path.parts
        or "\\" in raw
        or "\x00" in raw
        or path.is_absolute()
        or path.as_posix() != raw
        or any(part in {"", ".", ".."} for part in path.parts)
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
    if unsafe_path(raw):
        raise UploadRefused(f"bundle member has an unsafe path: {name!r}")
    return raw


def _join_stored(
    collected: _Collected, entry: LayerEntry, max_unpacked: int, max_entries: int
) -> None:
    """Add *entry*, a file already in the store, as if it had streamed in: the same
    path, entry and size limits, and the last of a repeated path kept."""
    collected.member(max_entries)
    path = _member_path(entry.path)
    if path is None or entry.digest is None or entry.directory:
        raise UploadRefused(f"bundle member is not a stored file: {entry.path!r}")
    _count_folders(collected, path)
    collected.unpack(entry.size or 0, max_unpacked)
    collected.entries[path] = LayerEntry(
        path, entry.digest, entry.size, mode=entry.mode
    )
    collected.flagged.discard(path)


def _consume(
    body: IO[bytes],
    storage: ObjectStorage,
    loop: asyncio.AbstractEventLoop,
    max_unpacked: int,
    max_entries: int,
    member_scan: Callable[[str, int], MemberScan] | None,
) -> _Collected:
    """Read the archive stream and store every regular member (worker thread),
    noting each one *member_scan*, if any, flags."""

    def wait(coroutine: Awaitable[_T]) -> _T:
        """Run a storage call on the loop; a failure there is the store's."""
        return result(asyncio.run_coroutine_threadsafe(coroutine, loop))  # type: ignore[arg-type]

    def result(future: Future[_T]) -> _T:
        """*future*'s value once done; a failure there is the store's."""
        try:
            return future.result()
        except UploadRefused:
            raise
        except Exception as exc:
            raise _StoreFailed from exc

    collected = _Collected()
    #: Small-member writes still running, in member order: path, write, size, mode.
    writing: deque[tuple[str, Future[StoredObject], int, int]] = deque()

    def settle(keep: int) -> None:
        """Wait for the oldest writes until at most *keep* run, recording each entry
        in member order so a repeated path still keeps its last member."""
        while len(writing) > keep:
            path, future, size, mode = writing.popleft()
            stored = result(future)
            collected.entries[path] = LayerEntry(path, stored.digest, size, mode=mode)

    def failed_write() -> BaseException | None:
        """Wait for every write still running; the first store failure among them,
        which a refusal found later must not hide."""
        failure = None
        while writing:
            try:
                writing.popleft()[1].result()
            except BaseException as exc:
                failure = failure or exc
        return failure

    def unpack(size: int, *, header: bool = False) -> None:
        """Count *size* bytes against *max_unpacked*, as `_Collected.unpack` does."""
        collected.unpack(size, max_unpacked, header=header)

    class _Charged(_BoundedTarInfo):
        """Extended headers count as unpacked bytes, as the files they precede do."""

        @classmethod
        def charge(cls, cost: int) -> None:
            """Count *cost* header bytes against the upload's unpacked limit."""
            unpack(cost, header=True)

    try:
        unzipped = io.BufferedReader(_Unzipped(body), buffer_size=STREAM_CHUNK_BYTES)
        with tarfile.open(fileobj=unzipped, mode="r|", tarinfo=_Charged) as archive:
            for member in archive:
                collected.member(max_entries)
                path = _member_path(member.name)
                if path is None:
                    if not member.isdir():
                        raise UploadRefused("bundle has a file at its archive root")
                    continue
                _count_folders(collected, path)
                if member.isdir():
                    if any(written == path for written, *_ in writing):
                        settle(0)
                    collected.entries[path] = LayerEntry(path, directory=True)
                    continue
                if not member.isreg():
                    kind = (
                        "link" if member.issym() or member.islnk() else "special file"
                    )
                    raise UploadRefused(f"bundle contains a {kind}: {path}")
                unpack(member.size)
                extracted = archive.extractfile(member)
                assert extracted is not None
                scan = None if member_scan is None else member_scan(path, member.size)
                source = io.BufferedReader(_ArchiveReader(extracted, scan))
                mode = EXECUTABLE_MODE if member.mode & 0o111 else REGULAR_MODE
                if member.size <= SMALL_OBJECT_BYTES:
                    data = read_exactly(source, member.size)
                    settle(SMALL_PUTS_IN_FLIGHT - 1)
                    writing.append(
                        (
                            path,
                            asyncio.run_coroutine_threadsafe(
                                storage.put_bytes(data), loop
                            ),
                            member.size,
                            mode,
                        )
                    )
                else:
                    settle(0)
                    stored = wait(storage.put_stream(source, size=member.size))
                    collected.entries[path] = LayerEntry(
                        path, stored.digest, member.size, mode=mode
                    )
                # A repeated path keeps its last member, so its last scan decides.
                if scan is not None and scan.close():
                    collected.flagged.add(path)
                else:
                    collected.flagged.discard(path)
            settle(0)
    except _StoreFailed as failed:
        raise failed.__cause__ from None  # type: ignore[misc]
    except UploadRefused:
        if (failure := failed_write()) is not None:
            raise failure from None
        raise
    except (tarfile.TarError, EOFError, OSError, zlib.error) as exc:
        if (failure := failed_write()) is not None:
            raise failure from None
        raise UploadRefused(f"upload is not a readable .tar.gz: {exc}") from exc
    finally:
        failed_write()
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
    entries: dict[str, LayerEntry], entry_file: str | None, prefix: str
) -> tuple[LayerEntry, ...]:
    """Entries under the bundle root *prefix*, re-rooted, with every parent directory
    present, as the written tree would list them; no entry file keeps the root."""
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
    # Review note: *entry_file* is used here, to refuse a rooted tree whose entry file
    # is missing or a directory, so the parameter stays.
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
    member_scan: Callable[[str, int], MemberScan] | None = None,
    stored: Sequence[LayerEntry] = (),
) -> StreamedBundle:
    """Store a `.tar.gz` arriving as *body* chunks, joined by *stored* files already
    in the store, rooted where *entry_file* sits (None keeps the archive's own root);
    *member_scan* gets each streamed file's path and size, never a stored one."""
    loop = asyncio.get_running_loop()

    def consume(reader: IO[bytes]) -> Awaitable[_Collected]:
        """Read the archive off *reader* in a thread of its own."""
        return loop.run_in_executor(
            ARCHIVE_READERS,
            _consume,
            reader,
            storage,
            loop,
            max_unpacked,
            max_entries,
            member_scan,
        )

    collected = await stream_into(consume, body)
    for entry in stored:
        _join_stored(collected, entry, max_unpacked, max_entries)
    return await _manifested(storage, collected, entry_file)


async def store_listed_bundle(
    storage: ObjectStorage,
    files: Sequence[LayerEntry],
    *,
    flagged: AbstractSet[str] = frozenset(),
    max_unpacked: int = MAX_BUNDLE_DECOMPRESSED_BYTES,
    max_entries: int = MAX_BUNDLE_ENTRIES,
    entry_file: str | None = "task.toml",
) -> StreamedBundle:
    """Store the layer manifest of *files*, already stored by digest, under the limits
    and rooting `store_streamed_bundle` applies; *flagged* paths a scan flagged."""
    collected = _listed(files, max_unpacked, max_entries)
    collected.flagged.update(path for path in flagged if path in collected.entries)
    return await _manifested(storage, collected, entry_file)


def check_listed(
    files: Sequence[LayerEntry],
    *,
    max_unpacked: int = MAX_BUNDLE_DECOMPRESSED_BYTES,
    max_entries: int = MAX_BUNDLE_ENTRIES,
) -> None:
    """Refuse *files*, by their paths and declared sizes, past the limits
    `store_listed_bundle` applies, before any of their bytes is fetched."""
    _listed(files, max_unpacked, max_entries)


def _listed(
    files: Sequence[LayerEntry], max_unpacked: int, max_entries: int
) -> _Collected:
    """*files*, each already in the store, joined as `store_streamed_bundle` joins
    stored files, under the same limits."""
    collected = _Collected()
    for file in files:
        _join_stored(collected, file, max_unpacked, max_entries)
    return collected


async def _manifested(
    storage: ObjectStorage, collected: _Collected, entry_file: str | None
) -> StreamedBundle:
    """Root the collected entries where *entry_file* sits and store their manifest."""
    try:
        prefix = (
            "" if entry_file is None else _bundle_prefix(collected.entries, entry_file)
        )
        entries = _rooted(collected.entries, entry_file, prefix)
        manifest = await storage.put_bytes(
            encode_layer_manifest(list(entries)), content_type=CONTENT_TYPE
        )
    except LayerManifestError as exc:
        raise UploadRefused(str(exc)) from exc
    # Review note: `prefix` is "" or "<folder>/", so this matches the whole segment;
    # a sibling such as `.task-extra/` never starts with `task/` (tested).
    flagged = frozenset(
        path.removeprefix(prefix)
        for path in collected.flagged
        if path.startswith(prefix)
    )
    return StreamedBundle(manifest, entries, collected.unpacked, flagged)


async def stream_into[T](
    store: Callable[[IO[bytes]], Awaitable[T]], body: AsyncIterator[bytes]
) -> T:
    """*store* run on a reader of the chunks of *body* as they arrive, with no spool;
    *body* itself is closed as soon as it is left, not any source it wraps."""
    loop = asyncio.get_running_loop()
    capacity = asyncio.Event()

    def dequeued() -> None:
        """Wake the producer on its event loop after the reader consumes a chunk."""
        loop.call_soon_threadsafe(capacity.set)

    chunks: queue.Queue[Any] = queue.Queue(maxsize=_QUEUE_CHUNKS)
    reader = io.BufferedReader(_QueueReader(chunks, dequeued), buffer_size=1024 * 1024)
    consumer = asyncio.ensure_future(store(reader))

    def consumed(_done: asyncio.Future[T]) -> None:
        """Release a producer whose store stopped without consuming another chunk."""
        capacity.set()

    consumer.add_done_callback(consumed)

    async def put(item: object) -> None:
        """Queue *item* for the reader, waiting while the queue is full."""
        while True:
            capacity.clear()
            try:
                chunks.put_nowait(item)
                return
            except queue.Full:
                if consumer.done():
                    return
                await capacity.wait()

    async def finish() -> T:
        """Hand the reader its end, then the store's result."""
        await put(_END)
        return await consumer

    try:
        try:
            async for chunk in body:
                if consumer.done():
                    break
                if chunk:
                    await put(chunk)
        finally:
            # The reader's end is on its way however the body is left, before its close.
            ending = asyncio.ensure_future(finish())
            if (close := getattr(body, "aclose", None)) is not None:
                await close()
    except BaseException:
        # The store runs on a thread no cancel stops, so it finishes before a refusal,
        # a failed close or any number of cancels leaves this call.
        with suppress(BaseException):
            await joined(ending)
        raise
    return await joined(ending)


async def staged_upload(
    storage: ObjectStorage, name: str, body: AsyncIterator[bytes], *, size: int
) -> None:
    """Write the *size* bytes arriving as *body* chunks to staging object *name*,
    with no spool; a body longer or shorter than *size* is refused."""
    received = 0

    # Review note (PR 1288): *body* is the request's own stream and is not closed here,
    # as on main; the server releases it when the refused request ends.
    async def counted() -> AsyncIterator[bytes]:
        """*body*'s chunks, refused once they pass *size*."""
        nonlocal received
        async for chunk in body:
            received += len(chunk)
            if received > size:
                raise UploadRefused(f"upload is longer than its declared {size} bytes")
            yield chunk

    try:
        await stream_into(
            lambda reader: storage.put_staged(name, reader, size=size), counted()
        )
    except CorruptObject as exc:
        raise UploadRefused(
            f"upload is {received} bytes, not its declared {size}"
        ) from exc
