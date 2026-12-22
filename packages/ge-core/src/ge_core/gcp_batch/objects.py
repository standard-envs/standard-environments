"""Named (non content-addressed) objects in the batch bucket.

`ObjectStorage` is a CAS and deliberately has no "put this at that name". The
manifest and done files are addressed by job and phase, so they need a tiny
named store: GCS in production, a directory in tests.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import IO, Any, Protocol, runtime_checkable
from uuid import uuid4

import google.auth
from google.api_core.exceptions import NotFound, PreconditionFailed

from ge_core.gcs_http import DEFAULT_HTTP_POOL_SIZE, gcs_client
from ge_core.storage_stream import run_blocking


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


class LocalNamedObjectStore:
    def __init__(self, root: Path) -> None:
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
        path = self._path(name)
        if not path.is_file():
            raise NamedObjectMissing(name)
        with path.open("rb") as stream:
            return stream.read(max_bytes)

    async def write(self, name: str, data: bytes) -> None:
        path = self._path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)

    async def write_new(self, name: str, data: bytes) -> bool:
        """Write *name* if it is free; False, leaving it as it was, when it is not."""
        return await asyncio.to_thread(self._write_new, name, data)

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

    def open_write(self, name: str) -> IO[str]:
        """A text file at *name*, written as it streams."""
        target = self._path(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        return target.open("w", encoding="utf-8")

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

    def open_read(self, name: str) -> IO[bytes]:
        """A reader downloading *name* in chunks; never the whole object at once."""
        blob = self._bucket.blob(name)
        if not blob.exists():
            raise NamedObjectMissing(name)
        reader: IO[bytes] = blob.open("rb")
        return reader

    def open_write(self, name: str) -> IO[str]:
        """A text writer uploading *name* in resumable chunks; closing it finishes."""
        writer: IO[str] = self._bucket.blob(name).open(
            "w", content_type="text/plain", encoding="utf-8"
        )
        return writer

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
