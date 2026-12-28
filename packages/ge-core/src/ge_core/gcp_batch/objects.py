"""Named (non content-addressed) objects in the batch bucket.

`ObjectStorage` is a CAS and deliberately has no "put this at that name". The
manifest and done files are addressed by job and phase, so they need a tiny
named store: GCS in production, a directory in tests.
"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, Protocol, cast, runtime_checkable
from uuid import uuid4

import google.auth
from google.api_core.exceptions import (
    NotFound,
    PreconditionFailed,
    RequestRangeNotSatisfiable,
)
from google.auth import downscoped

from ge_core.gcs_http import DEFAULT_HTTP_POOL_SIZE, gcs_client
from ge_core.storage_stream import (
    SMALL_OBJECT_BYTES,
    STREAM_CHUNK_BYTES,
    CorruptObject,
    run_blocking,
)


class NamedObjectMissing(FileNotFoundError):
    pass


@runtime_checkable
class NamedObjectStore(Protocol):
    async def read(self, name: str) -> bytes: ...

    async def read_prefix(self, name: str, max_bytes: int) -> bytes:
        """At most `max_bytes` of the object; never the whole of a large one."""
        ...

    async def write(self, name: str, data: bytes) -> None: ...

    async def exists(self, name: str) -> bool: ...

    def names(
        self, prefix: str, *, after: str = "", limit: int | None = None
    ) -> AsyncIterator[str]:
        """Object names under `prefix` sorting after `after`, in name order; at
        most `limit` of them, so a caller never buffers an unbounded listing."""
        ...

    async def delete_prefix(self, prefix: str) -> int:
        """Delete every object under `prefix`; return how many."""
        ...


class CreateOnlyObjectStore(NamedObjectStore, Protocol):
    """A named store that can also write a name once and never replace it."""

    async def write_new(self, name: str, data: bytes) -> bool:
        """Write *name* if it is free; False, leaving it as it was, when it is not."""
        ...


@dataclass(frozen=True)
class FolderToken:
    """A Google token that reads the objects of one folder of a bucket, by name."""

    bucket: str
    #: What each object's name starts with, up to and with its last slash.
    folder: str
    token: str = field(repr=False)
    expires_at: datetime


class LendingObjectStore(CreateOnlyObjectStore, Protocol):
    """A create-only store that can let another program read one folder itself."""

    async def lend(self, folder: str) -> FolderToken | None:
        """A token for *folder* and nothing else; None when no bucket is behind it."""
        ...


class WorkflowSaveStore(NamedObjectStore, Protocol):
    """A named store with streaming reads/writes and version-checked replaces."""

    def open_read(self, name: str) -> IO[bytes]:
        """Stream bytes from *name*, raising `NamedObjectMissing` when absent."""
        ...

    def open_write(
        self, name: str, *, content_type: str = "text/plain", atomic: bool = False
    ) -> IO[str]:
        """Stream UTF-8 text into *name*; with *atomic*, error aborts the write."""
        ...

    async def read_versioned(self, name: str) -> tuple[bytes, str] | None:
        """Return `(bytes, version)` for *name*, or None when absent."""
        ...

    async def write_versioned(
        self, name: str, data: bytes, expected: str | None
    ) -> bool:
        """Write *name* only when its version matches *expected* (None = absent)."""
        ...


@dataclass(frozen=True, slots=True)
class ListedNamedObject:
    """An object's live generation and stored length when it was listed."""

    name: str
    size: int
    generation: int

    def chunk_offsets(self) -> range:
        """Where to start each media read, including a GET for an empty object."""
        if self.size <= SMALL_OBJECT_BYTES:
            return range(1)
        return range(0, self.size, STREAM_CHUNK_BYTES)


@runtime_checkable
class ListedNamedObjectStore(Protocol):
    """A named store that can read the generation returned in its listing."""

    async def list_objects(self, prefix: str) -> list[ListedNamedObject]:
        """Return the listed objects in name order."""
        ...

    def read_object_chunk(self, entry: ListedNamedObject, start: int) -> bytes:
        """Fetch and verify one of the listed object's chunks."""
        ...


class _AbortableTextWriter:
    """Wrap a text writer so aborting terminates an underlying GCS `BlobWriter`."""

    def __init__(self, inner: IO[str]) -> None:
        """Keep *inner* (`TextIOWrapper` over `BlobWriter`, or a test double)."""
        self._inner = inner
        self._done = False

    def write(self, text: str) -> int:
        """Write one chunk of text to *inner*."""
        return self._inner.write(text)

    def flush(self) -> None:
        """Flush *inner*."""
        self._inner.flush()

    def close(self) -> None:
        """Commit and close *inner* once, aborting when that fails."""
        if self._done:
            return
        try:
            self._inner.close()
        except BaseException:
            self.abort()
            raise
        self._done = True

    def abort(self) -> None:
        """Terminate a GCS resumable upload without committing partial bytes."""
        if self._done:
            return
        self._done = True
        raw = getattr(self._inner, "buffer", self._inner)
        if hasattr(raw, "terminate"):
            # Not detached first: that sends held text, and can fail before this.
            raw.terminate()
        else:
            self._inner.close()

    def __enter__(self) -> _AbortableTextWriter:
        """Return this writer for context-managed streaming."""
        return self

    def __exit__(self, exc_type: Any, _exc: Any, _tb: Any) -> None:
        """Abort on error so partial objects never land; commit on clean exit."""
        if exc_type is not None:
            self.abort()
        else:
            self.close()

    def __getattr__(self, name: str) -> Any:
        """Delegate remaining text-IO attributes to *inner*."""
        return getattr(self._inner, name)


class _AtomicTextWriter:
    """Write UTF-8 text to a temp file; replace on clean close, unlink on error."""

    def __init__(self, target: Path) -> None:
        """Open a sibling temp file beside *target*."""
        target.parent.mkdir(parents=True, exist_ok=True)
        self._target = target
        self._tmp = target.with_name(f".{uuid4().hex}.tmp")
        self._handle: IO[str] = self._tmp.open("w", encoding="utf-8")
        self._done = False

    def write(self, text: str) -> int:
        """Write one chunk of text to the temp file."""
        return self._handle.write(text)

    def flush(self) -> None:
        """Flush buffered text to the temp file."""
        self._handle.flush()

    def close(self) -> None:
        """Close the temp file and atomically replace target."""
        if self._done:
            return
        self._done = True
        try:
            self._handle.close()
            self._tmp.replace(self._target)
        except BaseException:
            self._tmp.unlink(missing_ok=True)
            raise

    def abort(self) -> None:
        """Close and remove the temp file without touching target."""
        if self._done:
            return
        self._done = True
        try:
            self._handle.close()
        finally:
            self._tmp.unlink(missing_ok=True)

    def __enter__(self) -> _AtomicTextWriter:
        """Return this writer for context-managed streaming."""
        return self

    def __exit__(self, exc_type: Any, _exc: Any, _tb: Any) -> None:
        """Abort on error so partial files never land; commit on normal exit."""
        if exc_type is not None:
            self.abort()
        else:
            self.close()

    def __getattr__(self, name: str) -> Any:
        """Delegate remaining text-IO attributes to the underlying handle."""
        return getattr(self._handle, name)


class LocalNamedObjectStore:
    def __init__(self, root: Path) -> None:
        """Create the local root directory."""
        # Absolute, as `_path` compares each name's file with it as text; `resolve`
        # follows a symlink before a `..`, so the folder is the one the disk means.
        self._root = Path(root).resolve()
        self._root.mkdir(parents=True, exist_ok=True)

    def _path(self, name: str) -> Path:
        """*name*'s file, refused when the name climbs or lands outside the root."""
        root = os.path.join(self._root, "")
        path = os.path.normpath(self._root / name) + os.sep
        if ".." in Path(name).parts or not path.startswith(root):
            raise ValueError(f"unsafe object name: {name!r}")
        return Path(path)

    async def read(self, name: str) -> bytes:
        path = self._path(name)
        if not path.is_file():
            raise NamedObjectMissing(name)
        return path.read_bytes()

    async def read_prefix(self, name: str, max_bytes: int) -> bytes:
        """Read up to *max_bytes* of *name* in chunks without pre-allocating it."""
        path = self._path(name)
        if not path.is_file():
            raise NamedObjectMissing(name)
        chunks: list[bytes] = []
        remaining = max_bytes
        with path.open("rb") as stream:
            while remaining > 0:
                chunk = stream.read(min(remaining, 1024 * 1024))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
        return b"".join(chunks)

    async def write(self, name: str, data: bytes) -> None:
        path = self._path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)

    async def write_new(self, name: str, data: bytes) -> bool:
        """Write *name* if it is free; False, leaving it as it was, when it is not."""
        return await asyncio.to_thread(self._write_new, name, data)

    async def lend(self, folder: str) -> FolderToken | None:
        """None: these files are on this machine's disk, which no token opens."""
        return None

    def _write_new(self, name: str, data: bytes) -> bool:
        """The file work of `write_new`, for a worker thread."""
        path = self._path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        # A link fails on a taken name, and no reader ever sees a half-written file. A
        # crash may leave the temp file; `LiveRelayReader` skips names it does not know.
        tmp = path.with_name(f".{uuid4().hex}.tmp")
        try:
            tmp.write_bytes(data)
            os.link(tmp, path)
        except FileExistsError:
            return False
        finally:
            tmp.unlink(missing_ok=True)
        return True

    def open_read(self, name: str) -> IO[bytes]:
        """The object at *name*, read as it streams."""
        path = self._path(name)
        if not path.is_file():
            raise NamedObjectMissing(name)
        return path.open("rb")

    def open_write(
        self, name: str, *, content_type: str = "text/plain", atomic: bool = False
    ) -> IO[str]:
        """A text file at *name*, written as it streams; *atomic* replaces on close."""
        target = self._path(name)
        if atomic:
            return cast(IO[str], _AtomicTextWriter(target))
        target.parent.mkdir(parents=True, exist_ok=True)
        return target.open("w", encoding="utf-8")

    async def read_versioned(self, name: str) -> tuple[bytes, str] | None:
        """Return `(bytes, sha256)` for *name*, or None when absent."""
        return await asyncio.to_thread(self._read_versioned, name)

    def _read_versioned(self, name: str) -> tuple[bytes, str] | None:
        """Read *name* and its hash; a replace swaps the whole file, so no lock."""
        path = self._path(name)
        if not path.is_file():
            return None
        data = path.read_bytes()
        return data, hashlib.sha256(data).hexdigest()

    async def write_versioned(
        self, name: str, data: bytes, expected: str | None
    ) -> bool:
        """Write *name* only when its hash still matches *expected*."""
        return await asyncio.to_thread(self._write_versioned, name, data, expected)

    def _write_versioned(self, name: str, data: bytes, expected: str | None) -> bool:
        """Create or replace *name* if its current version matches *expected*."""
        if expected is None:
            return self._write_new(name, data)
        path = self._path(name)
        if not path.is_file():
            return False
        # Another process has its own store, so the lock is on the folder they share.
        folder = os.open(path.parent, os.O_RDONLY)
        try:
            fcntl.flock(folder, fcntl.LOCK_EX)
            if not path.is_file():
                return False
            if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                return False
            tmp = path.with_name(f".{uuid4().hex}.tmp")
            try:
                tmp.write_bytes(data)
                tmp.replace(path)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
            return True
        finally:
            os.close(folder)

    async def exists(self, name: str) -> bool:
        return self._path(name).is_file()

    async def names(
        self, prefix: str, *, after: str = "", limit: int | None = None
    ) -> AsyncIterator[str]:
        root = self._path(prefix)
        if not root.is_dir():
            return
        yielded = 0
        for file in sorted(p for p in root.rglob("*") if p.is_file()):
            if limit is not None and yielded >= limit:
                return
            name = file.relative_to(self._root).as_posix()
            if name > after:
                yielded += 1
                yield name

    async def delete_prefix(self, prefix: str) -> int:
        root = self._path(prefix)
        count = 0
        # GCS matches the prefix as a string, so an object named exactly it goes too.
        if root.is_file():
            root.unlink()
            count += 1
        if root.is_dir():
            for file in sorted(p for p in root.rglob("*") if p.is_file()):
                file.unlink()
                count += 1
        return count


def _reads_only(bucket: str, folder: str) -> downscoped.AccessBoundaryRule:
    """Google's rule for reading the objects under *folder* and doing nothing else."""
    # Without its last slash, run-1 would open run-10 too.
    if not folder.endswith("/"):
        raise ValueError(f"a folder's name ends with a slash: {folder!r}")
    # People choose parts of the name, so it is quoted: a quote mark in one would
    # otherwise end the text and let the rest of the name add to the rule.
    start = json.dumps(
        f"projects/_/buckets/{bucket}/objects/{folder}", ensure_ascii=False
    )
    return downscoped.AccessBoundaryRule(
        available_resource=f"//storage.googleapis.com/projects/_/buckets/{bucket}",
        available_permissions=["inRole:roles/storage.legacyObjectReader"],
        availability_condition=downscoped.AvailabilityCondition(
            f"resource.name.startsWith({start})"
        ),
    )


class GcsNamedObjectStore:
    """Named GCS objects using a reusable HTTP connection pool."""

    def __init__(
        self,
        bucket: str,
        *,
        project: str,
        client: Any = None,
        http_pool_size: int = DEFAULT_HTTP_POOL_SIZE,
    ) -> None:
        """Build a pooled SDK client unless the caller supplies its own transport."""
        if client is None:
            credentials, _ = google.auth.default(
                scopes=("https://www.googleapis.com/auth/cloud-platform",),
                quota_project_id=project,
            )
            client = gcs_client(
                credentials=credentials, project=project, http_pool_size=http_pool_size
            )
        self._client: Any = client
        self._bucket: Any = client.bucket(bucket)
        self._name = bucket

    async def close(self) -> None:
        await asyncio.to_thread(self._client.close)

    async def read(self, name: str) -> bytes:
        blob = self._bucket.blob(name)
        try:
            # Review note: `GE_STORAGE__HTTP_POOL_SIZE` sizes GCS connections and the
            # CAS adapter's call semaphore, never this shared pool, and this store had
            # no bound under it before. Making this read honor it would add a cap,
            # which needs a dated incident (Code rule 12).
            return await run_blocking(blob.download_as_bytes)
        except NotFound as exc:
            raise NamedObjectMissing(name) from exc

    async def read_prefix(self, name: str, max_bytes: int) -> bytes:
        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        blob = self._bucket.blob(name)
        try:  # GCS ranges are inclusive at both ends
            return await asyncio.to_thread(
                blob.download_as_bytes, start=0, end=max_bytes - 1
            )
        except NotFound as exc:
            raise NamedObjectMissing(name) from exc

    async def write(self, name: str, data: bytes) -> None:
        blob = self._bucket.blob(name)
        await asyncio.to_thread(
            blob.upload_from_string, data, content_type="application/json"
        )

    async def write_new(self, name: str, data: bytes) -> bool:
        """Write *name* if it is free; False, leaving it as it was, when it is not."""
        blob = self._bucket.blob(name)
        try:
            await asyncio.to_thread(
                blob.upload_from_string,
                data,
                content_type="application/json",
                if_generation_match=0,
            )
        except PreconditionFailed:
            return False
        return True

    async def lend(self, folder: str) -> FolderToken | None:
        """A token that reads the objects under *folder*, for as long as this store's
        own token has left; it lists nothing, and nothing can end it sooner."""
        # Review, shown invalid: "limit or reuse a job's tokens". Only a running job
        # with its own key gets here. `read` has no bound on this pool either, and a cap
        # needs a dated incident (Code rule 12). A kept token is data held between
        # requests (rule 13), and would outlast the check of the job's rows before it.
        return await run_blocking(lambda: self._lend(folder))

    def _lend(self, folder: str) -> FolderToken:
        """The two calls to Google behind `lend`, for a worker thread."""
        import requests
        from google.auth.transport.requests import Request

        credentials = downscoped.Credentials(
            source_credentials=self._client._credentials,
            credential_access_boundary=downscoped.CredentialAccessBoundary(
                rules=[_reads_only(self._name, folder)]
            ),
        )
        with requests.Session() as http:
            credentials.refresh(Request(http))
        token, ends = credentials.token, credentials.expiry
        # Review, shown invalid: "raise here, or a missing end is a 500". With no end in
        # Google's answer, google-auth takes the one of the token it was made from.
        assert token is not None and ends is not None
        # google-auth keeps the end in UTC, with no zone.
        return FolderToken(self._name, folder, token, ends.replace(tzinfo=UTC))

    def open_read(self, name: str) -> IO[bytes]:
        """A reader downloading *name* in chunks; never the whole object at once."""
        blob = self._bucket.blob(name)
        if not blob.exists():
            raise NamedObjectMissing(name)
        reader: IO[bytes] = blob.open("rb")
        return reader

    async def list_objects(self, prefix: str) -> list[ListedNamedObject]:
        """Keep the size and generation of each listed object."""

        def listed() -> list[ListedNamedObject]:
            """Read the prefix off the event loop and keep name order."""
            blobs = self._client.list_blobs(self._bucket, prefix=prefix)
            return sorted(
                (
                    ListedNamedObject(blob.name, int(blob.size), int(blob.generation))
                    for blob in blobs
                ),
                key=lambda entry: entry.name,
            )

        return await run_blocking(listed)

    def read_object_chunk(self, entry: ListedNamedObject, start: int) -> bytes:
        """Read one whole small object or an inclusive range of a larger one."""
        blob = self._bucket.blob(entry.name)
        expected = entry.size
        bounds: dict[str, int] = {}
        if entry.size > SMALL_OBJECT_BYTES:
            expected = min(STREAM_CHUNK_BYTES, entry.size - start)
            bounds = {"start": start, "end": start + expected - 1}
        try:
            # Workflow batches are create-only. If the saver replaces its ATIF or
            # run.json, the archive must break off at the listed generation.
            data: bytes = blob.download_as_bytes(
                raw_download=True, if_generation_match=entry.generation, **bounds
            )
        except NotFound as exc:
            raise NamedObjectMissing(entry.name) from exc
        except (PreconditionFailed, RequestRangeNotSatisfiable) as exc:
            raise CorruptObject(
                f"listed GCS generation unavailable: {entry.name}"
            ) from exc
        if len(data) != expected:
            raise CorruptObject(f"listed GCS object size changed: {entry.name}")
        return data

    def open_write(
        self, name: str, *, content_type: str = "text/plain", atomic: bool = False
    ) -> IO[str]:
        """Stream chunks into *name*; with *atomic*, an error aborts the upload."""
        inner: IO[str] = self._bucket.blob(name).open(
            "w", content_type=content_type, encoding="utf-8"
        )
        return cast(IO[str], _AbortableTextWriter(inner)) if atomic else inner

    async def read_versioned(self, name: str) -> tuple[bytes, str] | None:
        """Return `(bytes, generation)` for *name*, or None when absent."""

        def _read() -> tuple[bytes, str] | None:
            """Reload metadata and stream the matching generation's bytes."""
            blob = self._bucket.blob(name)
            try:
                blob.reload()
                generation = blob.generation
                with blob.open("rb", if_generation_match=generation) as reader:
                    data: bytes = reader.read()
            except NotFound:
                return None
            return data, str(generation)

        return await asyncio.to_thread(_read)

    async def write_versioned(
        self, name: str, data: bytes, expected: str | None
    ) -> bool:
        """Write *name* only when its GCS generation still matches *expected*."""
        blob = self._bucket.blob(name)
        generation = 0 if expected is None else int(expected)
        try:
            await asyncio.to_thread(
                blob.upload_from_string,
                data,
                content_type="application/json",
                if_generation_match=generation,
            )
        except PreconditionFailed:
            return False
        return True

    async def exists(self, name: str) -> bool:
        return bool(await asyncio.to_thread(self._bucket.blob(name).exists))

    async def names(
        self, prefix: str, *, after: str = "", limit: int | None = None
    ) -> AsyncIterator[str]:
        def _list() -> list[str]:
            # `start_offset` is inclusive, so one extra result covers `after`
            # itself; the bucket never hands back more than that page.
            blobs = self._client.list_blobs(
                self._bucket,
                prefix=prefix,
                start_offset=after or None,
                max_results=None if limit is None else limit + 1,
            )
            names = sorted(blob.name for blob in blobs if blob.name > after)
            return names if limit is None else names[:limit]

        for name in await asyncio.to_thread(_list):
            yield name

    async def delete_prefix(self, prefix: str) -> int:
        def _run() -> int:
            count = 0
            for blob in self._client.list_blobs(self._bucket, prefix=prefix):
                blob.delete()
                count += 1
            return count

        return await asyncio.to_thread(_run)
