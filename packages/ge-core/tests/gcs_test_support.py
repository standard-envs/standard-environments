from __future__ import annotations

import base64
import hashlib
import importlib
import io
import math
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

GCS_MODULE = "ge_core.adapters.gcs_storage"


def native_gcs_module():
    try:
        return importlib.import_module(GCS_MODULE)
    except ModuleNotFoundError as exc:
        if exc.name == GCS_MODULE:
            pytest.fail("native GCS adapter is missing")
        raise


def gcs_storage(client: FakeStorageClient, bucket: str = "ticket-119-cas") -> Any:
    return native_gcs_module().GcsStorage(
        bucket, project="ticket-119-project", client=client
    )


def google_exception(name: str, message: str) -> Exception:
    module = importlib.import_module("google.api_core.exceptions")
    return getattr(module, name)(message)


def digest_of(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def key_for(digest: str) -> str:
    algorithm, separator, hexdigest = digest.partition(":")
    if separator != ":" or algorithm != "sha256" or len(hexdigest) != 64:
        raise ValueError(digest)
    return f"sha256/{hexdigest[:2]}/{hexdigest[2:4]}/{hexdigest}"


@dataclass
class FakeObject:
    """One stored version of a fake object."""

    data: bytes
    content_type: str | None
    generation: int
    size_override: int | None = None
    #: GCS reports `md5Hash` for every object it wrote in one piece, and omits
    #: it for objects assembled by the compose API. The adapter's duplicate-put
    #: precheck reads it to verify an existing object without downloading, so
    #: the fake has to be able to withhold it -- otherwise the fallback path
    #: that keeps composite objects working is never exercised.
    md5_suppressed: bool = False
    created_at: float = 0.0


class FakeBlob:
    """One fake GCS object: its bytes, metadata and generation."""

    def __init__(
        self, bucket: FakeBucket, name: str, generation: int | None = None
    ) -> None:
        """A blob named *name* in *bucket*, pinned to *generation* when one is given."""
        self._bucket = bucket
        self.name = name
        self.chunk_size: int | None = None
        # As on a real handle: known once this handle uploads, reloads or is listed.
        self._generation: int | None = generation

    def _pinned(self) -> FakeObject:
        """The stored object, or not found once it is no longer this handle's
        generation, as a read or copy naming a generation answers."""
        obj = self._bucket.objects.get(self.name)
        if obj is None or self._generation not in (None, obj.generation):
            raise FileNotFoundError(self.name)
        return obj

    @property
    def size(self) -> int | None:
        obj = self._bucket.objects.get(self.name)
        if obj is None:
            return None
        return obj.size_override if obj.size_override is not None else len(obj.data)

    @property
    def md5_hash(self) -> str | None:
        """Base64 MD5 of the stored bytes, the way the real client spells it."""
        obj = self._bucket.objects.get(self.name)
        if obj is None or obj.md5_suppressed:
            return None
        return base64.b64encode(hashlib.md5(obj.data).digest()).decode("ascii")

    @property
    def time_created(self) -> Any:
        """When the object was stored, as the client's timezone-aware datetime."""
        from datetime import UTC, datetime

        obj = self._bucket.objects.get(self.name)
        return None if obj is None else datetime.fromtimestamp(obj.created_at, UTC)

    @property
    def generation(self) -> int | None:
        """The generation this handle last saw, None for a fresh `bucket.blob()`."""
        return self._generation

    def _learn_generation(self) -> FakeBlob:
        """Record the stored generation on this handle, as a server reply does."""
        self._generation = self._bucket.objects[self.name].generation
        return self

    @property
    def content_type(self) -> str | None:
        obj = self._bucket.objects.get(self.name)
        return obj.content_type if obj is not None else None

    def upload_from_string(
        self,
        data: bytes,
        *,
        content_type: str | None = None,
        if_generation_match: int | None = None,
        **kwargs: Any,
    ) -> None:
        self._upload(bytes(data), content_type, if_generation_match, kwargs)

    def upload_from_filename(
        self,
        filename: str,
        *,
        content_type: str | None = None,
        if_generation_match: int | None = None,
        **kwargs: Any,
    ) -> None:
        self._upload(
            Path(filename).read_bytes(), content_type, if_generation_match, kwargs
        )

    def upload_from_file(
        self,
        file_obj: Any,
        *,
        size: int | None = None,
        content_type: str | None = None,
        if_generation_match: int | None = None,
        **kwargs: Any,
    ) -> None:
        """Read the stream in `chunk_size` pieces, as a resumable upload does."""
        assert file_obj.tell() == 0, "upload streams must start at position 0"
        piece = self.chunk_size or 8 * 1024 * 1024
        parts: list[bytes] = []
        remaining = size
        while remaining is None or remaining > 0:
            want = piece if remaining is None else min(piece, remaining)
            data = file_obj.read(want)
            self._bucket.max_upload_read = max(self._bucket.max_upload_read, len(data))
            if not data:
                break
            parts.append(data)
            if remaining is not None:
                remaining -= len(data)
        self._upload(b"".join(parts), content_type, if_generation_match, kwargs)

    def rewrite(
        self,
        source: FakeBlob,
        *,
        token: str | None = None,
        if_generation_match: int | None = None,
        **kwargs: Any,
    ) -> tuple[str | None, int, int]:
        """Server-side copy of *source* to this name, honouring generation zero."""
        bucket = self._bucket
        bucket._enter_remote("rewrite", kwargs)
        try:
            bucket.rewrite_calls.append(
                {"source": source.name, "target": self.name, "token": token}
            )
            obj = source._pinned()
            if if_generation_match == 0 and self.name in bucket.objects:
                assert bucket.precondition_error is not None
                raise bucket.precondition_error
            bucket._store(self.name, obj.data, obj.content_type)
            return None, len(obj.data), len(obj.data)
        finally:
            bucket._leave_remote()

    def _upload(
        self,
        data: bytes,
        content_type: str | None,
        if_generation_match: int | None,
        kwargs: dict[str, Any],
    ) -> None:
        """Store *data* honouring the generation precondition, as GCS does."""
        bucket = self._bucket
        bucket._enter_remote("upload", kwargs)
        try:
            bucket.upload_calls.append(
                {
                    "key": self.name,
                    "data": data,
                    "content_type": content_type,
                    "if_generation_match": if_generation_match,
                    "chunk_size": self.chunk_size,
                    **kwargs,
                }
            )
            failure = bucket._next_failure("upload")
            if failure is not None:
                raise failure
            if bucket.block_uploads:
                bucket.block_started.set()
                if not bucket.block_release.wait(timeout=2):
                    raise TimeoutError("fake upload was never released")
            raced = bucket.race_before_create.pop(self.name, None)
            if raced is not None and self.name not in bucket.objects:
                bucket._store(self.name, raced, content_type)
            if if_generation_match == 0 and self.name in bucket.objects:
                if bucket.precondition_error is None:
                    raise RuntimeError("fake needs a PreconditionFailed exception")
                raise bucket.precondition_error
            if if_generation_match != 0:
                raise AssertionError(
                    "immutable CAS writes require if_generation_match=0"
                )
            bucket._store(self.name, data, content_type)
            if bucket.lost_upload_replies:
                raise bucket.lost_upload_replies.pop(0)
            self._learn_generation()
        finally:
            bucket._leave_remote()
            bucket.upload_complete.set()

    def _download(self, operation: str, kwargs: dict[str, Any]) -> bytes:
        bucket = self._bucket
        bucket._enter_remote(operation, kwargs)
        try:
            failure = bucket._next_failure("download")
            if failure is not None:
                raise failure
            try:
                data = bucket.objects[self.name].data
                start = kwargs.get("start")
                end = kwargs.get("end")
                if start is not None or end is not None:
                    return data[start or 0 : None if end is None else end + 1]
                return data
            except KeyError as exc:
                raise FileNotFoundError(self.name) from exc
        finally:
            bucket._leave_remote()

    def open(self, mode: str, **kwargs: Any) -> Any:
        """`Blob.open("rb")`: a stream that reads this handle's generation only."""
        assert mode == "rb"
        blob = self

        class Reader(io.BytesIO):
            """The bytes as they were at open, re-checked on each read."""

            def read(self, size: int | None = -1) -> bytes:
                """Read on, unless the generation was replaced meanwhile."""
                blob._pinned()
                return super().read(size)

        return Reader(self._download("open", kwargs))

    def download_as_bytes(self, **kwargs: Any) -> bytes:
        self._bucket.download_as_bytes_calls += 1
        return self._download("download_as_bytes", kwargs)

    def download_to_filename(self, filename: str, **kwargs: Any) -> None:
        self._bucket.download_to_filename_calls += 1
        Path(filename).write_bytes(self._download("download_to_filename", kwargs))

    def exists(self, **kwargs: Any) -> bool:
        bucket = self._bucket
        bucket._enter_remote("exists", kwargs)
        try:
            failure = bucket._next_failure("exists")
            if failure is not None:
                raise failure
            return self.name in bucket.objects
        finally:
            bucket._leave_remote()

    def reload(self, **kwargs: Any) -> None:
        bucket = self._bucket
        bucket._enter_remote("reload", kwargs)
        try:
            failure = bucket._next_failure("reload")
            if failure is not None:
                raise failure
            if self.name not in bucket.objects:
                raise FileNotFoundError(self.name)
            self._learn_generation()
        finally:
            bucket._leave_remote()

    def delete(
        self,
        client: Any = None,
        if_generation_match: int | None = None,
        if_generation_not_match: int | None = None,
        if_metageneration_match: int | None = None,
        if_metageneration_not_match: int | None = None,
        timeout: Any = None,
        retry: Any = None,
    ) -> None:
        """`Blob.delete`'s real parameters: it deletes this blob's own generation."""
        bucket = self._bucket
        call = {"generation": self.generation, "timeout": timeout, "retry": retry}
        bucket._enter_remote("delete", call)
        try:
            failure = bucket._next_failure("delete")
            if failure is not None:
                raise failure
            self._pinned()
            del bucket.objects[self.name]
        finally:
            bucket._leave_remote()

    def generate_signed_url(self, **kwargs: Any) -> str:
        self._bucket.signed_thread_ids.append(threading.get_ident())
        self._bucket.signed_calls.append({"key": self.name, **kwargs})
        if self._bucket.block_signing:
            self._bucket.signing_started.set()
            if not self._bucket.signing_release.wait(timeout=2):
                raise TimeoutError("fake signing was never released")
        return f"https://storage.test/{self._bucket.name}/{self.name}?signed=yes"


class FakePageIterator:
    def __init__(
        self,
        bucket: FakeBucket,
        *,
        prefix: str,
        page_size: int | None,
        page_token: str | None,
        kwargs: dict[str, Any],
    ) -> None:
        self._bucket = bucket
        self._prefix = prefix
        self._page_size = page_size or bucket.page_size
        self._kwargs = kwargs
        self.next_page_token = page_token

    @staticmethod
    def _offset(page_token: str | None) -> int:
        if page_token is None:
            return 0
        marker, separator, offset = page_token.partition(":")
        if marker != "opaque-page" or separator != ":":
            raise AssertionError(
                f"page token was not passed through opaquely: {page_token}"
            )
        return int(offset)

    @staticmethod
    def _page_token(offset: int) -> str:
        return f"opaque-page:{offset}"

    @property
    def pages(self) -> Iterator[list[FakeBlob]]:
        names = sorted(
            name for name in self._bucket.objects if name.startswith(self._prefix)
        )
        start = self._offset(self.next_page_token)
        for offset in range(start, len(names), self._page_size):
            self._bucket._enter_remote("list_page", self._kwargs)
            try:
                self._bucket.pages_requested += 1
                page_token = None if offset == 0 else self._page_token(offset)
                page_failures = self._bucket.list_page_failures.get(page_token, [])
                failure = page_failures.pop(0) if page_failures else None
                if failure is not None:
                    raise failure
                page = names[offset : offset + self._page_size]
                next_offset = offset + self._page_size
                self.next_page_token = (
                    self._page_token(next_offset) if next_offset < len(names) else None
                )
            finally:
                self._bucket._leave_remote()
            yield [self._bucket.blob(name)._learn_generation() for name in page]

    def __iter__(self) -> Iterator[FakeBlob]:
        for page in self.pages:
            yield from page


class FakeBucket:
    """An in-memory GCS bucket that records uploads, reads and rewrites."""

    def __init__(self, name: str, *, delay_seconds: float = 0.0) -> None:
        """An empty bucket named *name*."""
        self.name = name
        self.delay_seconds = delay_seconds
        self.page_size = 100
        self.objects: dict[str, FakeObject] = {}
        self.upload_calls: list[dict[str, Any]] = []
        self.rewrite_calls: list[dict[str, Any]] = []
        self.max_upload_read = 0
        self.list_calls: list[dict[str, Any]] = []
        self.signed_calls: list[dict[str, Any]] = []
        self.signed_thread_ids: list[int] = []
        self.remote_calls: list[tuple[str, dict[str, Any]]] = []
        self.download_as_bytes_calls = 0
        self.download_to_filename_calls = 0
        self.failures: dict[str, list[Exception]] = {}
        #: Raised after an upload is stored: the provider committed, the reply was lost.
        self.lost_upload_replies: list[Exception] = []
        self.list_page_failures: dict[str | None, list[Exception]] = {}
        self.race_before_create: dict[str, bytes] = {}
        self.precondition_error: Exception | None = None
        self.pages_requested = 0
        self.active_operations = 0
        self.max_active_operations = 0
        self.block_uploads = False
        self.block_started = threading.Event()
        self.block_release = threading.Event()
        self.upload_complete = threading.Event()
        self.block_signing = False
        self.signing_started = threading.Event()
        self.signing_release = threading.Event()
        self._generation = 0
        self._lock = threading.Lock()

    def blob(self, name: str, generation: int | None = None) -> FakeBlob:
        return FakeBlob(self, name, generation)

    def list_blobs(
        self,
        *,
        prefix: str = "",
        page_size: int | None = None,
        page_token: str | None = None,
        **kwargs: Any,
    ) -> FakePageIterator:
        self.list_calls.append(
            {
                "prefix": prefix,
                "page_size": page_size,
                "page_token": page_token,
                **kwargs,
            }
        )
        return FakePageIterator(
            self,
            prefix=prefix,
            page_size=page_size,
            page_token=page_token,
            kwargs=dict(kwargs),
        )

    def _store(self, name: str, data: bytes, content_type: str | None) -> None:
        """Write *data* at *name* as a new generation."""
        with self._lock:
            self._generation += 1
            self.objects[name] = FakeObject(
                data, content_type, self._generation, created_at=time.time()
            )

    def put_digest(
        self,
        digest: str,
        data: bytes,
        *,
        content_type: str | None = None,
        size_override: int | None = None,
    ) -> None:
        key = key_for(digest)
        self._store(key, data, content_type)
        self.objects[key].size_override = size_override

    def bytes_for(self, digest: str) -> bytes:
        return self.objects[key_for(digest)].data

    def delete_digest(self, digest: str) -> None:
        del self.objects[key_for(digest)]

    def _next_failure(self, operation: str) -> Exception | None:
        failures = self.failures.get(operation, [])
        return failures.pop(0) if failures else None

    def _enter_remote(self, operation: str, kwargs: dict[str, Any]) -> None:
        with self._lock:
            self.active_operations += 1
            self.max_active_operations = max(
                self.max_active_operations, self.active_operations
            )
            self.remote_calls.append((operation, dict(kwargs)))
        if self.delay_seconds:
            time.sleep(self.delay_seconds)

    def _leave_remote(self) -> None:
        with self._lock:
            self.active_operations -= 1


class FakeStorageClient:
    def __init__(self, *, delay_seconds: float = 0.0) -> None:
        self.delay_seconds = delay_seconds
        self.buckets: dict[str, FakeBucket] = {}
        self.requested_buckets: list[str] = []

    def bucket(self, name: str) -> FakeBucket:
        self.requested_buckets.append(name)
        return self.buckets.setdefault(
            name, FakeBucket(name, delay_seconds=self.delay_seconds)
        )

    def list_blobs(
        self,
        bucket_or_name: str | FakeBucket,
        *,
        prefix: str = "",
        page_size: int | None = None,
        page_token: str | None = None,
        **kwargs: Any,
    ) -> FakePageIterator:
        bucket = (
            bucket_or_name
            if isinstance(bucket_or_name, FakeBucket)
            else self.bucket(bucket_or_name)
        )
        return bucket.list_blobs(
            prefix=prefix,
            page_size=page_size,
            page_token=page_token,
            **kwargs,
        )


def finite_timeouts(bucket: FakeBucket) -> list[float]:
    values: list[float] = []
    for _operation, kwargs in bucket.remote_calls:
        timeout = kwargs.get("timeout")
        if isinstance(timeout, tuple):
            values.extend(float(item) for item in timeout)
        elif timeout is not None:
            values.append(float(timeout))
    return [value for value in values if math.isfinite(value) and value > 0]
