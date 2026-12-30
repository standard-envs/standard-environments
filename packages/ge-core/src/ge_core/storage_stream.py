"""Verified streaming reads and hashed streaming writes over object storage: the
content address is checked as bytes flow, so nothing is held whole or staged."""

from __future__ import annotations

import asyncio
import base64
import contextvars
import hashlib
import io
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from typing import IO, TYPE_CHECKING, Any

from ge_core.gcs_http import DEFAULT_HTTP_POOL_SIZE
from ge_core.thread_work import joined, shielded_thread

if TYPE_CHECKING:
    from ge_core.layer_manifest import LayerEntry
    from ge_core.ports.storage import ObjectStorage

#: Objects at or under this size are written in one request, and are the
#: largest single file a control-plane reader may hold.
SMALL_OBJECT_BYTES = 2 * 1024 * 1024
#: Default read size for a streamed object.
STREAM_CHUNK_BYTES = 1024 * 1024
#: GCS resumable uploads send this much per request; Google requires a 256 KiB multiple.
UPLOAD_CHUNK_BYTES = 8 * 1024 * 1024
#: Objects a caller may have in flight at once, unless `StorageSettings` says otherwise.
DEFAULT_UPLOAD_CONCURRENCY = 32
_UPLOAD_CHUNK_QUANTUM = 256 * 1024


async def upload_ordered[T, R](
    items: Sequence[T], upload: Callable[[T], Awaitable[R]], concurrency: int
) -> list[R]:
    """Share one iterator across upload workers and return receipts in input order."""
    pending = enumerate(items)
    receipts: dict[int, R] = {}

    async def worker() -> None:
        """Claim the next item only after the previous upload finishes."""
        for index, item in pending:
            receipts[index] = await upload(item)

    async with asyncio.TaskGroup() as group:
        workers = [
            group.create_task(worker()) for _ in range(min(concurrency, len(items)))
        ]
    for task in workers:
        task.result()  # TaskGroup alone does not propagate a cancelled child.
    return [receipts[index] for index in range(len(items))]


@dataclass
class _Upload:
    """One active CAS write and whether a waiting caller received creation credit."""

    task: asyncio.Task[bool]
    claimed: bool = False


class SharedUploads:
    """Coalesce simultaneous writes to the same digest for one storage adapter."""

    def __init__(self) -> None:
        """Keep only in-flight writes."""
        self._active: dict[tuple[asyncio.AbstractEventLoop, str], _Upload] = {}

    async def create(
        self,
        digest: str,
        operation: Callable[[], Coroutine[Any, Any, bool]],
        *,
        claim: bool = True,
        retain_source: bool = False,
    ) -> bool:
        """Give creation credit to the first surviving waiter that requests it."""
        key = asyncio.get_running_loop(), digest
        upload = self._active.get(key)
        owns_source = upload is None and retain_source
        if upload is None:
            upload = _Upload(asyncio.create_task(operation()))
            self._active[key] = upload

            def discard(completed: asyncio.Task[bool]) -> None:
                """Release the write even if all its waiters were cancelled."""
                # Credit belongs to callers sharing this write. After all cancel,
                # an independent retry creates no bytes and cannot inherit a receipt.
                self._active.pop(key, None)
                if not completed.cancelled():
                    completed.exception()

            upload.task.add_done_callback(discard)
        # A cancelled file owner must keep its path alive until the transfer ends.
        # Deliver cancellation before the caller can claim any bytes.
        created = await (
            joined(upload.task) if owns_source else asyncio.shield(upload.task)
        )
        if not claim or not created or upload.claimed:
            return False
        upload.claimed = True
        return True


class CorruptObject(ValueError):
    """An object's bytes do not match the content address they were read under."""


class TooLarge(ValueError):
    """An object is larger than the cap its reader allows; nothing was transferred."""


@dataclass(slots=True)
class ReadBudget:
    """The bytes that one pass over a trial may still read."""

    left: int
    #: What a small file counts as.
    least: int = 0

    def take(self, size: int) -> None:
        """Charge *size* bytes; past the budget this read and each later one is a
        TooLarge."""
        if size > self.left:
            self.left = 0
            raise TooLarge("agent_read_budget")
        self.left -= size


def validate_upload_chunk(chunk_bytes: int) -> int:
    """Return *chunk_bytes* when GCS accepts it as a resumable chunk size."""
    if chunk_bytes <= 0 or chunk_bytes % _UPLOAD_CHUNK_QUANTUM:
        raise ValueError("upload chunk size must be a positive multiple of 256 KiB")
    return chunk_bytes


class VerifyingReader(io.RawIOBase):
    """Reads chunks from *fetch* and raises `CorruptObject` at end of stream on a
    digest or size mismatch, so a consumer that reads to the end is verified."""

    def __init__(
        self,
        fetch: Callable[[int, int], bytes],
        *,
        digest: str,
        size: int,
        chunk_bytes: int = STREAM_CHUNK_BYTES,
    ) -> None:
        """Read *size* bytes of *digest* through *fetch*, *chunk_bytes* per request."""
        super().__init__()
        self._fetch = fetch
        self._digest = digest
        self._size = size
        self._chunk = chunk_bytes
        self._offset = 0
        self._hasher = hashlib.sha256()
        self._buffer = b""
        self._verified = False

    def readable(self) -> bool:
        """This reader only reads."""
        return True

    def readinto(self, target: bytearray | memoryview) -> int:  # type: ignore[override]
        """Fill *target* from the next fetched chunk; 0 means verified end of stream."""
        if not self._buffer:
            self._buffer = self._fetch_next()
        count = min(len(target), len(self._buffer))
        target[:count] = self._buffer[:count]
        self._buffer = self._buffer[count:]
        return count

    def verify_next_chunk(self) -> bool:
        """Hash and discard one range. False means the object verified at EOF."""
        if self.closed:
            raise ValueError("I/O operation on closed file")
        self._buffer = b""
        return bool(self._fetch_next())

    def _fetch_next(self) -> bytes:
        """Hash the next range and return it, or verify at the end."""
        if self._offset >= self._size:
            self._finish()
            return b""
        end = min(self._offset + self._chunk, self._size)
        data = self._fetch(self._offset, end - 1)
        if not data:
            raise CorruptObject(f"object ended early for {self._digest}")
        self._offset += len(data)
        if self._offset > self._size:
            raise CorruptObject(f"object is larger than recorded for {self._digest}")
        self._hasher.update(data)
        return data

    def _finish(self) -> None:
        """Verify the whole stream once, at its end."""
        if self._verified:
            return
        actual = f"sha256:{self._hasher.hexdigest()}"
        if self._offset != self._size or actual != self._digest:
            raise CorruptObject(f"object content does not match digest {self._digest}")
        self._verified = True


class HashingReader(io.RawIOBase):
    """Passes reads through from *source*, counting and hashing what was read."""

    def __init__(self, source: IO[bytes], *, md5: bool = False) -> None:
        """Wrap *source*; hash MD5 as well when *md5* is set."""
        super().__init__()
        self._source = source
        self.size = 0
        self._sha = hashlib.sha256()
        self._md5 = hashlib.md5() if md5 else None

    def readable(self) -> bool:
        """This reader only reads."""
        return True

    def tell(self) -> int:
        """Bytes read so far; upload clients ask before they start."""
        return self.size

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        """Accept only a seek to the current position: the source is forward-only."""
        if whence == io.SEEK_SET and offset == self.size:
            return self.size
        raise io.UnsupportedOperation("a hashing reader cannot seek")

    def readinto(self, target: bytearray | memoryview) -> int:  # type: ignore[override]
        """Fill *target* from the source, hashing the bytes; short only at end of
        stream, since upload clients read a short chunk as the last one."""
        filled = 0
        while filled < len(target):
            data = self._source.read(len(target) - filled)
            if not data:
                break
            target[filled : filled + len(data)] = data
            filled += len(data)
        self.size += filled
        self._sha.update(target[:filled])
        if self._md5 is not None:
            self._md5.update(target[:filled])
        return filled

    @property
    def digest(self) -> str:
        """The sha256 content address of everything read so far."""
        return f"sha256:{self._sha.hexdigest()}"

    @property
    def md5_base64(self) -> str:
        """The base64 MD5 of everything read, the form GCS reports as `md5Hash`."""
        assert self._md5 is not None, "construct with md5=True"
        return base64.b64encode(self._md5.digest()).decode("ascii")


def drain(reader: IO[bytes]) -> None:
    """Read *reader* to its end in chunks and close it, so a verifying reader
    checks the whole object without holding it."""
    with reader:
        while reader.read(STREAM_CHUNK_BYTES):
            pass


def read_exactly(source: IO[bytes], size: int) -> bytes:
    """Read *size* bytes from *source*, refusing a short or long stream; a raw
    reader returns one chunk per `read`, so this keeps reading until done."""
    data = bytearray()
    while len(data) < size:
        chunk = source.read(size - len(data))
        if not chunk:
            break
        data += chunk
    if len(data) != size or source.read(1):
        raise CorruptObject("stream length does not match its declared size")
    return bytes(data)


async def read_entry(storage: ObjectStorage, entry: LayerEntry, *, cap: int) -> bytes:
    """One manifest file's bytes: *cap* checked against the entry's recorded size
    before transfer, the content address checked after."""
    from ge_core.layer_manifest import digest_bytes

    if entry.directory or entry.digest is None or entry.size is None:
        raise ValueError(f"{entry.path} is not a file entry")
    if entry.size > cap:
        raise TooLarge(f"{entry.path} is {entry.size} bytes, over the {cap}-byte cap")
    if entry.size == 0:
        data = b""
    else:
        data = await storage.get_prefix(entry.digest, entry.size + 1)
    if len(data) != entry.size or digest_bytes(data) != entry.digest:
        raise CorruptObject(f"object content does not match digest {entry.digest}")
    return data


_BLOCKING_POOL: ThreadPoolExecutor | None = None


def blocking_pool() -> ThreadPoolExecutor:
    """The process's one pool for blocking GCS calls and stream reads, sized to the
    connection pool; threads start only as calls arrive."""
    global _BLOCKING_POOL
    if _BLOCKING_POOL is None:
        _BLOCKING_POOL = ThreadPoolExecutor(
            max_workers=DEFAULT_HTTP_POOL_SIZE, thread_name_prefix="storage"
        )
    return _BLOCKING_POOL


async def run_blocking[R](
    function: Callable[..., R], /, *args: Any, **kwargs: Any
) -> R:
    """Run *function* on the shared blocking pool in the caller's context."""
    context = contextvars.copy_context()
    return await asyncio.get_running_loop().run_in_executor(
        blocking_pool(), partial(context.run, function, *args, **kwargs)
    )


async def run_blocking_to_completion[T](operation: Callable[[], T]) -> T:
    """Run one blocking call off-loop and wait for it when cancelled."""
    return await shielded_thread(operation)


async def run_pooled_to_completion[T](operation: Callable[[], T]) -> T:
    """`run_blocking_to_completion` on the storage pool, for reads from a store."""
    return await joined(asyncio.create_task(run_blocking(operation)))


async def stored_chunks(
    storage: ObjectStorage, digest: str, size: int
) -> AsyncGenerator[bytes]:
    """A stored object's bytes, verified at the end and never held whole."""
    reader = await run_blocking(storage.open_reader, digest, expected_size=size)
    try:
        while chunk := await run_blocking(reader.read, STREAM_CHUNK_BYTES):
            yield chunk
    finally:
        reader.close()
