from __future__ import annotations

import asyncio
import base64
import dataclasses
import errno
import gzip
import hashlib
import io
import logging
import os
import random
import shutil
import stat
import tarfile
import tempfile
import threading
import time
import uuid
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timedelta
from itertools import batched
from pathlib import Path
from typing import IO, Any, BinaryIO, Literal, TypeVar, cast

import google.auth
import google.cloud.storage as storage
import requests
from google.api_core.exceptions import (
    BadGateway,
    DeadlineExceeded,
    Forbidden,
    GatewayTimeout,
    InternalServerError,
    NotFound,
    PreconditionFailed,
    RequestRangeNotSatisfiable,
    RetryError,
    ServiceUnavailable,
    TooManyRequests,
    from_http_response,
)
from google.auth.credentials import Credentials
from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import Request

from ge_core.adapters.gcs_upload_window import UploadStats, UploadWindow
from ge_core.adapters.local_storage import LocalFileStorage, _HashingWriter
from ge_core.gcs_http import DEFAULT_HTTP_POOL_SIZE, gcs_client
from ge_core.gcs_locations import (
    GCS_MULTI_REGIONS,
    GCS_PREDEFINED_DUAL_REGIONS,
    GCS_REGIONS,
    is_configurable_dual_region,
)
from ge_core.layer_manifest import (
    CONTENT_TYPE,
    EXECUTABLE_MODE,
    REGULAR_MODE,
    LayerEntry,
    decode_layer_manifest,
    digest_bytes,
    encode_layer_manifest,
    layered_source,
    selected_entries,
)
from ge_core.ports.storage import (
    StagedObject,
    StoredObject,
    enforce_materialisation_logical_size,
)
from ge_core.publish_progress import file_done
from ge_core.storage_stream import (
    DEFAULT_UPLOAD_CONCURRENCY,
    SMALL_OBJECT_BYTES,
    STREAM_CHUNK_BYTES,
    UPLOAD_CHUNK_BYTES,
    CorruptObject,
    HashingReader,
    SharedUploads,
    VerifyingReader,
    read_exactly,
    run_blocking,
    upload_ordered,
    validate_upload_chunk,
)
from ge_core.thread_work import joined, shielded_thread

_logger = logging.getLogger(__name__)
#: What one staging delete did; only a refusal is worth a warning.
_StagingDelete = Literal["deleted", "gone", "refused"]
_TIMEOUT = 30.0
_MAX_ATTEMPTS = 4
#: Full-jitter backoff base; the ceiling doubles per attempt from here.
_BACKOFF_BASE_SECONDS = 0.05
#: Cloud Storage JSON batch limit: https://docs.cloud.google.com/storage/docs/batch
_GCS_BATCH_SIZE = 100
#: Provider 5xx/429 plus the transport failures `retry=None` stops the client retrying
#: (a token refresh's included); a replayed upload settles by metadata (generation 0).
TRANSIENT_ERRORS = (
    BadGateway,
    DeadlineExceeded,
    GatewayTimeout,
    InternalServerError,
    ServiceUnavailable,
    TooManyRequests,
    TransportError,
    ConnectionError,
    requests.exceptions.ConnectionError,
    requests.exceptions.ChunkedEncodingError,
    requests.exceptions.Timeout,
)
_T = TypeVar("_T")


def _backoff_delay(attempt: int) -> float:
    """Full-jitter backoff over the exponential ceiling, so concurrent retries
    do not re-trip a burst filter in lockstep (2026-12-21)."""
    return random.uniform(0, _BACKOFF_BASE_SECONDS * (2**attempt))


def _transient(error: BaseException) -> bool:
    """Unwrap known retry and credential wrappers without following policy errors."""
    seen: set[int] = set()
    while isinstance(error, (RefreshError, RetryError)):
        if id(error) in seen:
            return False
        seen.add(id(error))
        cause = error.cause if isinstance(error, RetryError) else error.__cause__
        if not isinstance(cause, BaseException):
            return False
        error = cause
    if isinstance(error, requests.exceptions.SSLError):
        # Retry interrupted TLS records. Refuse certificate and policy errors.
        detail = str(error).lower()
        return "certificate" not in detail and any(
            marker in detail
            for marker in (
                "unexpected_eof",
                "eof occurred",
                "connection reset",
                "timed out",
            )
        )
    if isinstance(error, OSError) and error.errno in {
        errno.ENETUNREACH,
        errno.EHOSTUNREACH,
    }:
        return True
    return isinstance(error, TRANSIENT_ERRORS + (TimeoutError,))


def _key_for(digest: str) -> str:
    algorithm, separator, hexdigest = digest.partition(":")
    if (
        separator != ":"
        or algorithm != "sha256"
        or len(hexdigest) != 64
        or any(character not in "0123456789abcdef" for character in hexdigest)
    ):
        raise ValueError(f"expected 'sha256:<64 hex>', got {digest!r}")
    return f"sha256/{hexdigest[:2]}/{hexdigest[2:4]}/{hexdigest}"


def _key_prefix_for(prefix: str) -> str:
    digest_prefix = "sha256:"
    if digest_prefix.startswith(prefix):
        hexdigest_prefix = ""
    elif prefix.startswith(digest_prefix):
        hexdigest_prefix = prefix.removeprefix(digest_prefix)
    else:
        hexdigest_prefix = prefix
    if len(hexdigest_prefix) <= 2:
        return f"sha256/{hexdigest_prefix}"
    if len(hexdigest_prefix) <= 4:
        return f"sha256/{hexdigest_prefix[:2]}/{hexdigest_prefix[2:]}"
    return f"sha256/{hexdigest_prefix[:2]}/{hexdigest_prefix[2:4]}/{hexdigest_prefix}"


def _digest_file(path: Path) -> tuple[str, int]:
    hasher = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            hasher.update(chunk)
            size += len(chunk)
    return f"sha256:{hasher.hexdigest()}", size


def _md5_of(data: bytes) -> str:
    """The base64 MD5 GCS reports as an object's `md5Hash`."""
    return base64.b64encode(hashlib.md5(data).digest()).decode("ascii")


def _digest_and_md5_file(path: Path) -> tuple[str, int, str]:
    """One pass, both hashes: our address and the one the provider publishes.

    Read together rather than in two passes because the caller needs both to
    settle a duplicate put and the file may be gigabytes.
    """
    sha = hashlib.sha256()
    md5 = hashlib.md5()
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            sha.update(chunk)
            md5.update(chunk)
            size += len(chunk)
    return (
        f"sha256:{sha.hexdigest()}",
        size,
        base64.b64encode(md5.digest()).decode("ascii"),
    )


def _first_error(group: BaseExceptionGroup[BaseException]) -> BaseException:
    """The one exception to re-raise from a cancelled `TaskGroup`.

    `TaskGroup` reports an `ExceptionGroup`, which is correct for it and wrong
    for every caller here: they catch domain exceptions -- `ValueError` for a
    content-address conflict, `OSError` for a read failure -- and a group slips
    past all of them, turning a fail-closed refusal into an unhandled error.
    Nothing is hidden by unwrapping: the group is flattened and the chosen
    exception keeps the rest as its context, and in practice there is almost
    always exactly one, because the first failure cancels its siblings.

    Non-cancellation errors are preferred over `CancelledError` so the cause is
    returned rather than one of its consequences.
    """
    flattened: list[BaseException] = []

    def walk(error: BaseException) -> None:
        if isinstance(error, BaseExceptionGroup):
            for nested in error.exceptions:
                walk(nested)
        else:
            flattened.append(error)

    walk(group)
    for error in flattened:
        if not isinstance(error, asyncio.CancelledError):
            return error
    return flattened[0] if flattened else group


def _copy_and_digest(source: Path, target: Path) -> tuple[str, int]:
    hasher = hashlib.sha256()
    size = 0
    with source.open("rb") as incoming, target.open("wb") as outgoing:
        while chunk := incoming.read(1024 * 1024):
            outgoing.write(chunk)
            hasher.update(chunk)
            size += len(chunk)
    return f"sha256:{hasher.hexdigest()}", size


def _clear_target(target: Path, remove_root: bool) -> None:
    if not target.exists() or target.is_symlink():
        return
    for child in target.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink(missing_ok=True)
    if remove_root:
        target.rmdir()


def _validate_materialisation_target(target: Path) -> bool:
    if target.is_symlink() or (target.exists() and not target.is_dir()):
        raise ValueError("materialisation target must be a non-symlink directory")
    if target.exists() and any(target.iterdir()):
        raise ValueError("materialisation target must be empty")
    return not target.exists()


def _create_materialisation_target(target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)


def _prepare_layer_entry(target: Path, entry: LayerEntry) -> tuple[Path, Path] | None:
    output = target.joinpath(*entry.path.split("/"))
    if entry.directory:
        output.mkdir(parents=True, exist_ok=True)
        return None
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=output.parent, suffix=".tmp")
    os.close(fd)
    return Path(name), output


def _link_layer_entry(target: Path, entry: LayerEntry) -> None:
    """Recreate a file link entry as the link the run tree held."""
    output = target.joinpath(*entry.path.split("/"))
    output.parent.mkdir(parents=True, exist_ok=True)
    assert entry.link is not None
    os.symlink(entry.link, output)


def _publish_layer_entry(staged: Path, output: Path, mode: int) -> None:
    os.replace(staged, output)
    output.chmod(mode)


class _OneGeneration(io.RawIOBase):
    """Reads one generation of a staging object a range at a time; once the object is
    replaced that generation is gone, which a read reports as `FileNotFoundError`."""

    def __init__(self, fetch: Callable[[int, int], bytes], size: int) -> None:
        """Read *size* bytes through *fetch*, which is bound to the generation."""
        super().__init__()
        self._fetch = fetch
        self._size = size
        self._offset = 0
        self._buffer = b""

    def readable(self) -> bool:
        """This reader only reads."""
        return True

    def readinto(self, target: bytearray | memoryview) -> int:  # type: ignore[override]
        """Fill *target* from the next fetched range; 0 at the end."""
        if not self._buffer:
            if self._offset >= self._size:
                return 0
            end = min(self._offset + STREAM_CHUNK_BYTES, self._size)
            self._buffer = self._fetch(self._offset, end - 1)
            self._offset += len(self._buffer)
        count = min(len(target), len(self._buffer))
        target[:count] = self._buffer[:count]
        self._buffer = self._buffer[count:]
        return count


class GcsStorage:
    """Content-addressed objects in one GCS bucket, read as verified streams."""

    def __init__(
        self,
        bucket: str,
        *,
        project: str,
        client: storage.Client | None = None,
        credentials: Credentials | None = None,
        signing_service_account: str | None = None,
        http_pool_size: int = DEFAULT_HTTP_POOL_SIZE,
        max_concurrency: int | None = None,
        upload_concurrency: int = DEFAULT_UPLOAD_CONCURRENCY,
        upload_chunk_bytes: int = UPLOAD_CHUNK_BYTES,
    ) -> None:
        """Open the bucket; *upload_chunk_bytes* must be a multiple GCS accepts."""
        if not bucket.strip():
            raise ValueError("GCS bucket must be nonempty")
        if not project.strip():
            raise ValueError("GCS project must be nonempty")
        if max_concurrency is None:
            max_concurrency = http_pool_size
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be positive")
        if upload_concurrency < 1:
            raise ValueError("upload_concurrency must be positive")
        self._upload_chunk = validate_upload_chunk(upload_chunk_bytes)
        native_client = client is None
        if native_client:
            credentials, _ = google.auth.default(
                scopes=("https://www.googleapis.com/auth/cloud-platform",),
                quota_project_id=project,
            )
            client = gcs_client(
                credentials=credentials, project=project, http_pool_size=http_pool_size
            )
        assert client is not None
        self._client = client
        self._credentials = credentials
        self._signing_service_account = signing_service_account
        self._bucket = self._client.bucket(bucket)
        #: Provider calls in flight, sized to the connection pool by default (the
        #: principal set both to 10,000 on 2026-10-21 so reads never queue at 16).
        self._operations = asyncio.Semaphore(max_concurrency)
        #: Limit open temporary copies across concurrent tree walks.
        self._layer_staging = asyncio.Semaphore(upload_concurrency)
        #: Each distinct file or manifest transfer takes one slot after deduplication.
        self._object_uploads = UploadWindow(upload_concurrency)
        self._upload_concurrency = upload_concurrency
        self._credential_refresh = threading.Lock()
        self._materialisations = asyncio.Semaphore(2)
        self._uploads = SharedUploads()
        self._attempt_uploads = SharedUploads()
        self._single_attempt = ContextVar[bool]("single_attempt", default=False)
        self._receipts: ContextVar[Callable[[str, int], Awaitable[None]] | None] = (
            ContextVar("gcs_upload_receipts", default=None)
        )
        self._bytes_read = 0
        self._bytes_read_lock = threading.Lock()
        if native_client:
            self._validate_bucket()

    async def close(self) -> None:
        """Close the SDK client."""
        await asyncio.to_thread(self._client.close)

    @property
    def location(self) -> str | None:
        """The bucket location reported by GCS, when available."""
        raw = getattr(self._bucket, "location", None)
        if not isinstance(raw, str):
            return None
        return raw.strip().lower() or None

    @property
    def data_locations(self) -> frozenset[str]:
        """Member regions reported for a configurable dual-region bucket."""
        raw = getattr(self._bucket, "data_locations", None)
        if not isinstance(raw, (list, tuple, set, frozenset)):
            return frozenset()
        return frozenset(
            item.strip().lower()
            for item in raw
            if isinstance(item, str) and item.strip()
        )

    @property
    def placement_known(self) -> bool:
        """Whether bucket metadata establishes placement for transfer metering."""
        location = self.location
        kind = getattr(self._bucket, "location_type", None)
        if not location or not isinstance(kind, str):
            return False
        kind = kind.strip().lower()
        raw = getattr(self._bucket, "data_locations", None)
        if raw is not None:
            return (
                kind == "dual-region"
                and isinstance(raw, list)
                and len(raw) == 2
                and is_configurable_dual_region(location, self.data_locations)
            )
        if kind == "region":
            return location in GCS_REGIONS
        if kind == "multi-region":
            return location in GCS_MULTI_REGIONS
        return kind == "dual-region" and location in GCS_PREDEFINED_DUAL_REGIONS

    # Review (2026-12-15) asked to put this on the port: API test fakes stand in for
    # the port, the API's WholeBundleGuard forwards this attribute, and the consumer
    # (STA-988) reads it with getattr as the saved runner did, so the port stays as is.
    @property
    def bytes_read(self) -> int:
        """CAS object payload bytes received through this adapter; staged reads and
        request overhead are not counted, so this is never a wire byte count."""
        return self._bytes_read

    def _count_read(self, size: int) -> None:
        """Add one leaf read's received payload; reads finish on several threads."""
        with self._bytes_read_lock:
            self._bytes_read += size

    def _download_bytes(self, blob: Any, **kwargs: Any) -> bytes:
        """`download_as_bytes`, counted on its worker thread so a cancelled caller
        still counts what arrived."""
        data = blob.download_as_bytes(**kwargs)
        self._count_read(len(data))
        return data

    def _download_to(self, blob: Any, target: Path) -> None:
        """`download_to_filename`, counting the written file on its worker thread."""
        blob.download_to_filename(str(target), timeout=_TIMEOUT, retry=None)
        self._count_read(target.stat().st_size)

    @property
    def upload_concurrency(self) -> int:
        """The `StorageSettings.upload_concurrency` this store was opened with."""
        return self._upload_concurrency

    @property
    def upload_stats(self) -> UploadStats:
        """Report the active upload limit independently of the configured ceiling."""
        return self._object_uploads.stats

    def is_transient(self, error: BaseException) -> bool:
        """A provider 5xx/429 or transport failure, the set `_call` retries."""
        return _transient(error)

    def _validate_bucket(self) -> None:
        """Require object listing and try to learn placement with separate retries."""

        def list_one() -> None:
            """Consume the lazy iterator to check list access."""
            blobs = self._client.list_blobs(
                self._bucket, max_results=1, page_size=1, timeout=_TIMEOUT, retry=None
            )
            next(iter(blobs), None)

        try:
            self._retry_bucket_call(list_one)
        except NotFound as exc:
            raise FileNotFoundError(f"no GCS bucket {self._bucket.name}") from exc

        if self.placement_known or not hasattr(self._bucket, "reload"):
            return
        try:
            self._retry_bucket_call(
                lambda: self._bucket.reload(timeout=_TIMEOUT, retry=None)
            )
        except Exception as exc:
            _logger.warning(
                "GCS bucket %s placement unavailable (%s)",
                self._bucket.name,
                type(exc).__name__,
            )

    @staticmethod
    def _retry_bucket_call(operation: Callable[[], None]) -> None:
        """Retry a transient failure during synchronous bucket initialization."""
        for attempt in range(_MAX_ATTEMPTS):
            try:
                operation()
                return
            except Exception as exc:
                if not _transient(exc) or attempt + 1 == _MAX_ATTEMPTS:
                    raise
                time.sleep(_backoff_delay(attempt))

    @property
    def _active_uploads(self) -> SharedUploads:
        """Coalesce writers with matching retry budgets under one semaphore."""
        return self._attempt_uploads if self._single_attempt.get() else self._uploads

    @property
    def upload_attempts(self) -> int:
        """Share the same attempt budget with the dataset transfer executor."""
        return _MAX_ATTEMPTS

    @contextmanager
    def single_attempt(self) -> Iterator[None]:
        """Leave retry scheduling to the calling worker and its child tasks."""
        token = self._single_attempt.set(True)
        try:
            yield
        finally:
            self._single_attempt.reset(token)

    async def _call(
        self, function: Callable[..., _T], /, *args: Any, **kwargs: Any
    ) -> _T:
        attempts = 1 if self._single_attempt.get() else _MAX_ATTEMPTS
        for attempt in range(attempts):
            try:
                async with self._operations:
                    return await run_blocking(function, *args, **kwargs)
            except Exception as exc:
                if not _transient(exc):
                    raise
                retrying = attempt + 1 < attempts
                if self._object_uploads.writing:
                    self._object_uploads.failure(exc, retrying=retrying)
                if not retrying:
                    raise
                await asyncio.sleep(_backoff_delay(attempt))
        raise AssertionError("unreachable retry state")

    async def _finish_on_cancel(self, operation: Coroutine[Any, Any, _T]) -> _T:
        """Await *operation*; a cancel, however often repeated, waits for its end."""
        return await joined(asyncio.create_task(operation))

    async def _reload(self, blob: Any, digest: str) -> int:
        try:
            await self._call(blob.reload, timeout=_TIMEOUT, retry=None)
        except (NotFound, FileNotFoundError) as exc:
            raise FileNotFoundError(f"no object for {digest}") from exc
        if blob.size is None:
            raise ValueError(f"object size is unavailable for {digest}")
        return int(blob.size)

    async def _read_bytes(self, digest: str) -> bytes:
        blob = self._bucket.blob(_key_for(digest))
        provider_size = await self._reload(blob, digest)
        try:
            data = await self._call(
                self._download_bytes, blob, timeout=_TIMEOUT, retry=None
            )
        except (NotFound, FileNotFoundError) as exc:
            raise FileNotFoundError(f"no object for {digest}") from exc
        if len(data) != provider_size:
            raise ValueError(
                f"object size does not match provider metadata for {digest}"
            )
        if digest_bytes(data) != digest:
            raise ValueError(f"object content does not match digest {digest}")
        return data

    async def _read_prefix(self, digest: str, max_bytes: int) -> bytes:
        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        blob = self._bucket.blob(_key_for(digest))
        provider_size = await self._reload(blob, digest)
        if provider_size == 0:
            return b""
        expected_size = min(provider_size, max_bytes)
        try:
            data = await self._call(
                self._download_bytes,
                blob,
                start=0,
                end=expected_size - 1,
                timeout=_TIMEOUT,
                retry=None,
            )
        except (NotFound, FileNotFoundError) as exc:
            raise FileNotFoundError(f"no object for {digest}") from exc
        if len(data) != expected_size:
            raise ValueError(f"object prefix size does not match for {digest}")
        return data

    async def _download_file(
        self, digest: str, target: Path, *, expected_size: int | None = None
    ) -> int:
        blob = self._bucket.blob(_key_for(digest))
        provider_size = await self._reload(blob, digest)
        if expected_size is not None and provider_size != expected_size:
            raise ValueError(f"layer blob size does not match manifest for {digest}")
        try:
            # A cancel waits for the write, so the cleanup below never races it.
            await self._finish_on_cancel(self._call(self._download_to, blob, target))
            actual_digest, actual_size = await asyncio.to_thread(_digest_file, target)
            if actual_size != provider_size or actual_digest != digest:
                raise ValueError(
                    f"downloaded blob does not match content address {digest}"
                )
            return actual_size
        except BaseException:
            await asyncio.to_thread(target.unlink, missing_ok=True)
            raise

    async def _already_present(
        self,
        blob: Any,
        digest: str,
        size: int,
        md5_of_source: Callable[[], Coroutine[Any, Any, str]],
    ) -> bool:
        """Whether an equal object is stored, asked with one `exists` before any body is
        sent; *md5_of_source* is awaited only when the bucket already holds the key."""
        try:
            exists = await self._call(blob.exists, timeout=_TIMEOUT, retry=None)
        except NotFound:
            exists = False
        if not exists:
            return False
        return await self._settle_from_metadata(
            blob, digest, size, await md5_of_source()
        )

    async def _settle_from_metadata(
        self, blob: Any, digest: str, size: int, expected_md5: str
    ) -> bool:
        """Decide a duplicate put from object metadata, without reading bytes.

        Returns True when the provider's own record of the object proves it is
        the content we were about to upload, and False when the metadata
        cannot answer -- which is the caller's cue to fall back to reading the
        object. A mismatch is never "cannot answer": it raises, because an
        object of the wrong size or the wrong hash sitting under our key is
        exactly the corruption the content address exists to catch, and finding
        it cheaply must not make it quieter.

        `md5Hash` is absent only for objects the compose API assembled, which
        this adapter never creates. The fallback is there because "the provider
        did not tell us" and "the provider told us it matches" are different
        answers, and only one of them is a verification.

        **Why MD5 is enough here and sha256 is not required.** This decides
        whether to *skip a write*, not whether to trust a read: every path that
        hands these bytes back re-derives the content address and refuses on a
        mismatch (`_download_file` re-hashes what it fetched, `_read_bytes`
        checks `digest_bytes(data) != digest`). So a wrong object sitting under
        a key is caught on the way out regardless of what this decided on the
        way in, and size + MD5 is a cheap agreement check rather than the
        integrity boundary.
        """
        await self._reload(blob, digest)
        provider_size = blob.size
        if provider_size is None or int(provider_size) != size:
            raise ValueError(f"existing object conflicts with digest {digest}")
        provider_md5 = getattr(blob, "md5_hash", None)
        if not provider_md5:
            return False
        if provider_md5 != expected_md5:
            raise ValueError(f"existing object conflicts with digest {digest}")
        return True

    def _upload_blob(self, key: str) -> Any:
        """A blob for writing, with the configured resumable chunk size."""
        blob = self._bucket.blob(key)
        blob.chunk_size = self._upload_chunk
        return blob

    async def _upload_bytes(
        self, digest: str, data: bytes, content_type: str | None
    ) -> bool:
        """Upload *data* at *digest* unless already there; True if written."""
        blob = self._upload_blob(_key_for(digest))

        async def md5_when_present() -> str:
            return _md5_of(data)

        if await self._already_present(blob, digest, len(data), md5_when_present):
            return False
        try:
            await self._call(
                blob.upload_from_string,
                data,
                content_type=content_type,
                if_generation_match=0,
                timeout=_TIMEOUT,
                retry=None,
            )
        except PreconditionFailed as exc:
            settled = await self._settle_from_metadata(
                blob, digest, len(data), _md5_of(data)
            )
            if settled:
                return False
            existing = await self._read_bytes(digest)
            if existing != data:
                raise ValueError(
                    f"existing object conflicts with digest {digest}"
                ) from exc
            return False
        if blob.size is None:
            await self._reload(blob, digest)
        if int(blob.size) != len(data):
            raise ValueError(f"uploaded object size does not match for {digest}")
        return True

    async def _upload_file(
        self, digest: str, source: Path, size: int, content_type: str | None
    ) -> bool:
        """Upload *source* at *digest* unless already there; True if written."""
        blob = self._upload_blob(_key_for(digest))

        async def md5_when_present() -> str:
            # Only reached when the bucket already holds this digest, so the
            # file is read for its hash exactly when that hash gets compared.
            _, _, md5 = await asyncio.to_thread(_digest_and_md5_file, source)
            return md5

        if await self._already_present(blob, digest, size, md5_when_present):
            return False
        try:
            await self._call(
                blob.upload_from_filename,
                str(source),
                content_type=content_type,
                if_generation_match=0,
                timeout=_TIMEOUT,
                retry=None,
            )
        except PreconditionFailed as exc:
            # The object is already there. Ask the provider what it holds
            # rather than fetching it: on a corpus that dedups 15x, downloading
            # every duplicate to re-verify bytes we are holding on local disk
            # is the difference between an 11 GB upload and an 11 GB upload
            # plus 158 GB of egress. One pass over `source` gives both the
            # address we claim and the hash the provider publishes, so this
            # also keeps the "staged source changed" check the download path
            # made.
            source_digest, source_size, source_md5 = await asyncio.to_thread(
                _digest_and_md5_file, source
            )
            if (source_digest, source_size) != (digest, size):
                raise ValueError(f"staged source changed for {digest}") from exc
            if await self._settle_from_metadata(blob, digest, size, source_md5):
                return False
            fd, name = tempfile.mkstemp()
            os.close(fd)
            existing = Path(name)
            try:
                await self._download_file(digest, existing, expected_size=size)
                if await shielded_thread(_digest_file, source) != (digest, size):
                    raise ValueError(f"staged source changed for {digest}")
            finally:
                existing.unlink(missing_ok=True)
            return False
        if blob.size is None:
            await self._reload(blob, digest)
        if int(blob.size) != size:
            raise ValueError(f"uploaded object size does not match for {digest}")
        return True

    @contextmanager
    def upload_receipts(
        self, record: Callable[[str, int], Awaitable[None]]
    ) -> Iterator[None]:
        """Follow the caller's transfers, including its worker tasks."""
        token = self._receipts.set(record)
        try:
            yield
        finally:
            self._receipts.reset(token)

    async def put_bytes(
        self,
        data: bytes,
        *,
        content_type: str | None = None,
        newly_stored: bool = False,
    ) -> StoredObject:
        """Report payload size or only the bytes this writer created."""
        digest = digest_bytes(data)

        async def upload() -> bool:
            """The shared write keeps its slot even if a waiter is cancelled."""
            async with self._object_uploads.slot():
                written = await self._upload_bytes(digest, data, content_type)
                if written:
                    self._object_uploads.success(len(data))
                return written

        created = await self._active_uploads.create(digest, upload, claim=newly_stored)
        if record := self._receipts.get():
            await record(digest, len(data))
        size = len(data) if not newly_stored or created else 0
        return StoredObject(digest=digest, size_bytes=size, content_type=content_type)

    async def _put_staged_file(
        self,
        digest: str,
        source: Path,
        size: int,
        content_type: str | None = None,
        *,
        newly_stored: bool = False,
    ) -> tuple[StoredObject, bool]:
        """Only a layered upload needs to claim the new file bytes."""

        async def upload() -> bool:
            """Count a file once, including probes, retries and receipt verification."""
            async with self._object_uploads.slot():
                written = await self._upload_file(digest, source, size, content_type)
                if written:
                    self._object_uploads.success(size)
                return written

        created = await self._active_uploads.create(
            digest, upload, claim=newly_stored, retain_source=True
        )
        return (
            StoredObject(digest=digest, size_bytes=size, content_type=content_type),
            created,
        )

    async def put_file(
        self,
        source: Path,
        *,
        expected_digest: str,
        content_type: str | None = None,
    ) -> StoredObject:
        """Stream one regular file into CAS without reading it whole.

        `(digest, size)` come from a chunked, off-loop hash -- the same
        `_digest_file` every other streaming path here uses -- and a mismatch
        against the caller's `expected_digest` is refused before any upload
        starts. Publication then goes through `_put_staged_file`, so
        generation-zero conditional create and its replay/mutation check stay
        the single authority on what actually reached the bucket.

        `source` is caller-owned, unlike the private temp files `put_dir` and
        `put_dir_layered` stage themselves -- nothing stops another process
        from mutating it while the upload is in flight. The replay branch
        already catches that (it re-hashes `source` after downloading the
        winner). A same-size mutation during a *winning* generation-zero
        create would not: `_upload_file`'s own post-upload check is size-only,
        because the bytes it already verified came from its own staged copy.
        So `put_file` re-hashes `source` from disk once more after publishing,
        every time, and refuses to hand back a receipt if that no longer
        matches what was staged -- the object may already be in the bucket
        under this digest, but the caller never gets told it succeeded.
        """
        source = Path(source)
        digest, size = await shielded_thread(_digest_file, source)
        if digest != expected_digest:
            raise ValueError(
                f"expected digest {expected_digest!r} does not match "
                f"computed digest {digest!r} for {source}"
            )
        stored, _created = await self._put_staged_file(
            digest, source, size, content_type
        )
        if await shielded_thread(_digest_file, source) != (digest, size):
            raise ValueError(f"staged source changed for {digest}")
        if record := self._receipts.get():
            await record(digest, size)
        return stored

    async def put_dir(
        self, source: Path, *, overrides: Mapping[str, bytes] | None = None
    ) -> StoredObject:
        """Stage the archive with file substitutions before hashing it."""
        source = Path(source)
        if not source.is_dir():
            raise NotADirectoryError(source)
        fd, name = tempfile.mkstemp(suffix=".tar.gz")
        os.close(fd)
        staged = Path(name)
        try:
            await asyncio.to_thread(self._pack_archive, source, staged, overrides)
            digest, size = await asyncio.to_thread(_digest_file, staged)
            stored, _created = await self._put_staged_file(
                digest, staged, size, "application/gzip"
            )
            return stored
        finally:
            staged.unlink(missing_ok=True)

    @staticmethod
    def _pack_archive(
        source: Path, target: Path, overrides: Mapping[str, bytes] | None = None
    ) -> None:
        """Use the same deterministic packer as the local store."""
        with target.open("wb") as handle:
            writer = _HashingWriter(handle)
            LocalFileStorage._pack_dir_into(
                source, cast("IO[bytes]", writer), overrides
            )

    async def _layer_one_file(
        self, relative: str, path: Path
    ) -> tuple[LayerEntry, int]:
        """Stage, store, and describe the file at *path* as entry *relative*.

        Returns the entry and the bytes this call *created* -- zero when the
        object was already stored, which is what keeps `size_bytes` a count of
        new content rather than of content seen.
        """
        async with self._layer_staging:
            digest, size = await asyncio.to_thread(_digest_file, path)
            fd, name = tempfile.mkstemp()
            os.close(fd)
            staged = Path(name)
            try:
                staged_digest, staged_size = await asyncio.to_thread(
                    _copy_and_digest, path, staged
                )
                if (staged_digest, staged_size) != (digest, size):
                    raise ValueError(f"source changed while layering: {path}")
                _stored, created = await self._put_staged_file(
                    digest, staged, size, newly_stored=True
                )
            finally:
                staged.unlink(missing_ok=True)
            mode = (
                EXECUTABLE_MODE
                if stat.S_IMODE(path.stat().st_mode) & 0o111
                else REGULAR_MODE
            )
            entry = LayerEntry(path=relative, digest=digest, size=size, mode=mode)
            if record := self._receipts.get():
                await record(digest, size)
            file_done()
            return entry, size if created else 0

    async def put_dir_layered(
        self, source: Path, *, resolve_links: bool = False
    ) -> StoredObject:
        """Store a directory as per-file content-addressed objects; links follow
        `layered_source`'s rule.

        Files go up **concurrently**, bounded by `upload_concurrency`. The
        serial version moved 11.3 GB of the APEX corpus in 28 minutes on a
        gigabit-class link -- ~7 MB/s -- because it never had more than one
        request outstanding and every one of 85,186 objects paid a full
        round-trip in series. Nothing about the manifest changes: entries are
        placed by their index in the sorted walk, so the encoded layer manifest
        is byte-identical to what the serial path produced and the digest a
        publication pins does not move.

        Per-object semantics are also unchanged -- each file is still staged,
        re-hashed against its source, and put through `_put_staged_file`, so
        the presence probe, generation-zero create, and verified receipt all
        happen exactly as they did one at a time.
        """
        source = Path(source).resolve()
        if not source.is_dir():
            raise NotADirectoryError(source)
        # Positional slots, filled out of order and read back in order: the
        # manifest is a function of the sorted walk, never of completion order.
        slots: list[LayerEntry | None] = []
        pending: list[tuple[int, str, Path]] = []
        layered = layered_source(source, resolve_links=resolve_links)
        for relative, path in layered.paths:
            if path is None:
                slots.append(LayerEntry(path=relative, directory=True))
                continue
            slots.append(None)
            pending.append((len(slots) - 1, relative, path))

        stored_bytes = 0
        if pending:
            try:
                results = await upload_ordered(
                    pending,
                    lambda item: self._layer_one_file(item[1], item[2]),
                    self.upload_concurrency,
                )
            except BaseExceptionGroup as group_error:
                raise _first_error(group_error) from group_error
            for (index, relative, _path), (entry, created_bytes) in zip(
                pending, results, strict=True
            ):
                slots[index] = dataclasses.replace(
                    entry, link=layered.links.get(relative)
                )
                stored_bytes += created_bytes

        entries = [entry for entry in slots if entry is not None]
        manifest = encode_layer_manifest(entries)
        stored_manifest = await self.put_bytes(manifest, content_type=CONTENT_TYPE)
        return StoredObject(
            digest=stored_manifest.digest,
            size_bytes=stored_bytes,
            content_type=CONTENT_TYPE,
        )

    async def materialise_dir(
        self,
        digest: str,
        target: Path,
        *,
        select: Callable[[LayerEntry], bool] | None = None,
    ) -> None:
        async with self._materialisations:
            await self._materialise_dir(digest, target, select)

    async def _materialise_dir(
        self,
        digest: str,
        target: Path,
        select: Callable[[LayerEntry], bool] | None = None,
    ) -> None:
        raw = await self._read_bytes(digest)
        entries = selected_entries(decode_layer_manifest(raw), select)
        enforce_materialisation_logical_size(entry.size or 0 for entry in entries)
        target = Path(target)
        remove_root = await self._finish_on_cancel(
            asyncio.to_thread(_validate_materialisation_target, target)
        )
        try:
            await self._finish_on_cancel(
                asyncio.to_thread(_create_materialisation_target, target)
            )
            for entry in entries:
                if entry.link is not None:
                    await self._finish_on_cancel(
                        asyncio.to_thread(_link_layer_entry, target, entry)
                    )
                    continue
                prepared = await self._finish_on_cancel(
                    asyncio.to_thread(_prepare_layer_entry, target, entry)
                )
                if prepared is None:
                    continue
                staged, output = prepared
                assert entry.digest is not None and entry.size is not None
                await self._finish_on_cancel(
                    self._download_file(entry.digest, staged, expected_size=entry.size)
                )
                await self._finish_on_cancel(
                    asyncio.to_thread(
                        _publish_layer_entry,
                        staged,
                        output,
                        entry.mode or REGULAR_MODE,
                    )
                )
        except BaseException:
            await asyncio.to_thread(_clear_target, target, remove_root)
            raise

    async def get_bytes(self, digest: str) -> bytes:
        return await self._read_bytes(digest)

    async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
        return await self._read_prefix(digest, max_bytes)

    def read_range(self, digest: str, start: int, end: int) -> bytes:
        """Bytes *start* through *end* of one object, unverified (blocking)."""
        return self._fetch_range(_key_for(digest), digest, start, end)

    def _fetch_range(self, key: str, digest: str, start: int, end: int) -> bytes:
        """One ranged read, retried on transient provider errors (blocking)."""
        blob = self._bucket.blob(key)
        data = self._fetch_blob_range(blob, f"object for {digest}", start, end)
        self._count_read(len(data))
        return data

    def _fetch_blob_range(self, blob: Any, what: str, start: int, end: int) -> bytes:
        """One ranged read of *blob*, at its generation when the handle names one,
        retried on transient provider errors (blocking)."""
        for attempt in range(_MAX_ATTEMPTS):
            try:
                return cast(
                    "bytes",
                    blob.download_as_bytes(
                        start=start, end=end, timeout=_TIMEOUT, retry=None
                    ),
                )
            except RequestRangeNotSatisfiable:
                return b""
            except (NotFound, FileNotFoundError) as exc:
                raise FileNotFoundError(f"no {what}") from exc
            except Exception as exc:
                if not _transient(exc) or attempt + 1 == _MAX_ATTEMPTS:
                    raise
                time.sleep(_backoff_delay(attempt))
        raise AssertionError("unreachable retry state")

    def open_reader(
        self,
        digest: str,
        *,
        expected_size: int,
        chunk_bytes: int = STREAM_CHUNK_BYTES,
    ) -> BinaryIO:
        """A blocking verified stream of one object, fetched a range at a time."""
        key = _key_for(digest)
        reader = VerifyingReader(
            lambda start, end: self._fetch_range(key, digest, start, end),
            digest=digest,
            size=expected_size,
            chunk_bytes=chunk_bytes,
        )
        return cast("BinaryIO", reader)

    @property
    def generation_namespace(self) -> str:
        """Name the globally unique bucket and the CAS key scheme in it."""
        return f"gcs://{self._bucket.name}/sha256"

    def open_generation_reader(
        self,
        digest: str,
        *,
        expected_size: int,
        generation: int,
        chunk_bytes: int = STREAM_CHUNK_BYTES,
    ) -> BinaryIO:
        """Verify raw bytes only while the requested generation is live."""
        blob = self._bucket.blob(_key_for(digest))

        def fetch(start: int, end: int) -> bytes:
            """Make one conditional request and propagate transport errors."""
            try:
                data: bytes = blob.download_as_bytes(
                    start=start,
                    end=end,
                    raw_download=True,
                    if_generation_match=generation,
                    timeout=_TIMEOUT,
                    retry=None,
                )
            except (NotFound, PreconditionFailed, RequestRangeNotSatisfiable) as exc:
                raise CorruptObject("live GCS generation unavailable") from exc
            self._count_read(len(data))
            return data

        return cast(
            "BinaryIO",
            VerifyingReader(
                fetch, digest=digest, size=expected_size, chunk_bytes=chunk_bytes
            ),
        )

    async def put_stream(
        self,
        reader: IO[bytes],
        *,
        size: int,
        content_type: str | None = None,
    ) -> StoredObject:
        """Store *size* bytes of *reader* via a staging object, no local file."""
        if size < 0:
            raise ValueError("size must not be negative")
        if size <= SMALL_OBJECT_BYTES:
            data = await asyncio.to_thread(read_exactly, reader, size)
            return await self.put_bytes(data, content_type=content_type)
        staging = self._upload_blob(f"staging/{uuid.uuid4().hex}")
        hashing = HashingReader(reader, md5=True)
        if self._credentials is not None:
            # The stream is read once, so the upload is never retried; its token is.
            await self._call(
                self._fresh_token, self._credentials, self._credential_refresh
            )
        try:
            async with self._operations:
                await run_blocking(
                    staging.upload_from_file,
                    hashing,
                    size=size,
                    content_type=content_type,
                    if_generation_match=0,
                    timeout=_TIMEOUT,
                    retry=None,
                )
            trailing: bytes = await asyncio.to_thread(reader.read, 1)
            if hashing.size != size or trailing:
                raise CorruptObject("stream length does not match its declared size")
            digest = hashing.digest
            await self._publish_staged(staging, digest, size, hashing.md5_base64)
        finally:
            await self._delete_staging(staging)
        return StoredObject(digest=digest, size_bytes=size, content_type=content_type)

    async def _delete_staging(self, blob: Any) -> _StagingDelete:
        """Delete one staging copy; a refused delete is logged and left for the sweep,
        since the copy is never what a digest key serves."""
        # Blob.delete removes the blob's own generation (set by the upload), so a
        # versioned bucket keeps no noncurrent copy.
        try:
            await self._call(blob.delete, timeout=_TIMEOUT, retry=None)
        except (NotFound, FileNotFoundError):
            return "gone"
        except Forbidden as exc:
            _logger.warning(
                "staging object %s kept: delete refused: %s", blob.name, exc
            )
            return "refused"
        return "deleted"

    async def sweep_staging(self, *, older_than: timedelta) -> int:
        """Delete every version of `staging/` objects older than *older_than*
        that a crashed `put_stream` left; returns how many were deleted."""
        cutoff = time.time() - older_than.total_seconds()

        def stale() -> list[Any]:
            """Every version of each staging object older than the cutoff."""
            blobs = self._client.list_blobs(
                self._bucket, prefix="staging/", versions=True, timeout=_TIMEOUT
            )
            return [
                blob
                for blob in blobs
                if blob.time_created is not None
                and blob.time_created.timestamp() < cutoff
            ]

        # Review note (2026-10-10): a sweep whose deletes are all refused exits
        # cleanly on purpose. Refusals are logged with their count, and staging copies
        # serve no digest key, so failing the content sweep over them would stop it
        # removing anything else it may.
        outcomes = [
            await self._delete_staging(blob) for blob in await self._call(stale)
        ]
        if refused := outcomes.count("refused"):
            _logger.warning("sweep_staging left %d stale staging objects", refused)
        return outcomes.count("deleted")

    async def _publish_staged(
        self, staging: Any, digest: str, size: int, md5: str
    ) -> None:
        """Copy a staged object to its content address server-side, unless an
        identical object is already there."""
        target = self._bucket.blob(_key_for(digest))

        async def staged_md5() -> str:
            """The MD5 the staged upload already computed."""
            return md5

        if await self._already_present(target, digest, size, staged_md5):
            return
        token: str | None = None
        try:
            while True:
                token, _done, _total = await self._call(
                    target.rewrite,
                    staging,
                    token=token,
                    if_generation_match=0,
                    timeout=_TIMEOUT,
                    retry=None,
                )
                if token is None:
                    return
        except PreconditionFailed:
            if not await self._settle_from_metadata(target, digest, size, md5):
                raise ValueError(
                    f"existing object for {digest} has no checksum to compare"
                ) from None

    async def extract_dir(self, digest: str, target: Path) -> None:
        async with self._materialisations:
            await self._extract_dir(digest, Path(target))

    async def _extract_dir(self, digest: str, target: Path) -> None:
        if target.is_symlink() or (target.exists() and not target.is_dir()):
            raise ValueError("materialisation target must be a non-symlink directory")
        if target.exists() and any(target.iterdir()):
            raise ValueError("materialisation target must be empty")
        remove_root = not target.exists()
        fd, name = tempfile.mkstemp(suffix=".tar.gz")
        os.close(fd)
        staged = Path(name)
        try:
            await self._finish_on_cancel(self._download_file(digest, staged))
            target.mkdir(parents=True, exist_ok=True)
            await self._finish_on_cancel(
                asyncio.to_thread(self._extract_archive_file, staged, target)
            )
        except BaseException:
            await asyncio.to_thread(_clear_target, target, remove_root)
            raise
        finally:
            staged.unlink(missing_ok=True)

    @staticmethod
    def _extract_archive_file(source: Path, target: Path) -> None:
        with (
            source.open("rb") as raw,
            gzip.GzipFile(fileobj=raw, mode="rb") as compressed,
            tarfile.open(fileobj=compressed, mode="r|") as archive,
        ):
            archive.extractall(path=target, filter="data")

    async def exists(self, digest: str) -> bool:
        blob = self._bucket.blob(_key_for(digest))
        try:
            return bool(await self._call(blob.exists, timeout=_TIMEOUT, retry=None))
        except NotFound:
            return False

    def _object_metadata_batch(
        self,
        digests: tuple[str, ...],
        expected_sizes: Mapping[str, int] | None,
        *,
        include_generation: bool = False,
        partial_inventory: bool = False,
    ) -> dict[str, int] | None:
        """Check exact-key metadata for one batch of digests."""
        keys = tuple(map(_key_for, digests))
        fields = "name" if expected_sizes is None else "name,size"
        if include_generation:
            fields = "name,size,generation"
        batch = self._client.batch()
        for key in keys:
            batch.api_request(
                method="GET",
                path=self._bucket.blob(key).path,
                query_params={"fields": fields},
                timeout=_TIMEOUT,
            )
        try:
            responses = batch.finish(raise_exception=False)
        except ValueError as exc:
            raise OSError("incomplete or invalid GCS presence batch response") from exc
        if len(responses) != len(keys):
            raise OSError("incomplete GCS presence batch response")
        missing = any(response.status_code == 404 for response in responses)
        if missing and not include_generation:
            return None
        inventory_matches = not missing
        generations: dict[str, int] = {}
        for digest, key, response in zip(digests, keys, responses, strict=True):
            if response.status_code == 404:
                continue
            if response.status_code != 200:
                raise from_http_response(response)
            try:
                metadata = response.json()
            except ValueError as exc:
                raise OSError("invalid GCS presence batch metadata") from exc
            if not isinstance(metadata, dict) or metadata.get("name") != key:
                raise OSError("unexpected key in GCS presence batch response")
            if expected_sizes is None:
                continue
            size = metadata.get("size")
            # Objects.get encodes size as an unsigned decimal string.
            if not isinstance(size, str) or not (size.isascii() and size.isdecimal()):
                raise OSError("missing or invalid size in GCS presence batch response")
            try:
                stored_size = int(size)
            except ValueError as exc:
                raise OSError("invalid size in GCS presence batch response") from exc
            if stored_size != expected_sizes[digest]:
                if partial_inventory:
                    raise CorruptObject(f"wrong size for {digest}")
                inventory_matches = False
            if include_generation:
                generation = metadata.get("generation")
                if (
                    not isinstance(generation, str)
                    or len(generation) > 19
                    or not generation.isascii()
                    or not generation.isdecimal()
                    or not 0 < int(generation) < 2**63
                ):
                    raise OSError("missing or invalid generation in GCS metadata")
                generations[digest] = int(generation)
        return generations if inventory_matches or partial_inventory else None

    async def all_exist(
        self, digests: Sequence[str], *, expected_sizes: Mapping[str, int] | None = None
    ) -> bool:
        """Confirm the set with GCS metadata batches and no object downloads."""
        for group in batched(digests, _GCS_BATCH_SIZE):
            if (
                await self._call(self._object_metadata_batch, group, expected_sizes)
                is None
            ):
                return False
            file_done(len(group))
        return True

    async def object_generations(
        self, expected_sizes: Mapping[str, int]
    ) -> dict[str, int] | None:
        """Check live metadata once per exact-key batch without downloading objects."""
        return await self._generations(expected_sizes, partial_inventory=False)

    async def available_generations(
        self, expected_sizes: Mapping[str, int]
    ) -> dict[str, int]:
        """Keep matches beside 404s. Wrong sizes and provider failures raise."""
        found = await self._generations(expected_sizes, partial_inventory=True)
        if found is None:
            raise OSError("incomplete GCS inventory")
        return found

    async def _generations(
        self, expected_sizes: Mapping[str, int], *, partial_inventory: bool
    ) -> dict[str, int] | None:
        """Return live versions, omitting absent keys only for partial inventories."""
        generations: dict[str, int] = {}
        for group in batched(expected_sizes, _GCS_BATCH_SIZE):
            result = await self._finish_on_cancel(
                self._call(
                    self._object_metadata_batch,
                    group,
                    expected_sizes,
                    include_generation=True,
                    partial_inventory=partial_inventory,
                )
            )
            if result is None:
                return None
            generations.update(result)
        return generations

    async def stat(self, digest: str) -> int:
        blob = self._bucket.blob(_key_for(digest))
        return await self._reload(blob, digest)

    async def delete(self, digest: str) -> bool:
        """Remove one object; True if it existed (459)."""
        blob = self._bucket.blob(_key_for(digest))
        try:
            await self._call(blob.delete, timeout=_TIMEOUT, retry=None)
        except (NotFound, FileNotFoundError):
            return False
        return True

    def _list_page(
        self, provider_prefix: str, page_token: str | None
    ) -> tuple[list[Any], str | None]:
        iterator = self._client.list_blobs(
            self._bucket,
            prefix=provider_prefix,
            page_size=100,
            page_token=page_token,
            timeout=_TIMEOUT,
            retry=None,
        )
        page = next(iter(iterator.pages), None)
        if page is None:
            return [], None
        return list(page), cast("str | None", iterator.next_page_token)

    async def iter_digests(self, prefix: str = "") -> AsyncIterator[str]:
        provider_prefix = _key_prefix_for(prefix)
        page_token: str | None = None
        while True:
            page, next_page_token = await self._call(
                self._list_page, provider_prefix, page_token
            )
            for blob in page:
                hexdigest = blob.name.rsplit("/", 1)[-1]
                digest = f"sha256:{hexdigest}"
                _key_for(digest)
                if digest.startswith(prefix) or hexdigest.startswith(prefix):
                    yield digest
            if next_page_token is None:
                return
            page_token = next_page_token

    @staticmethod
    def _fresh_token(credentials: Credentials, refresh_lock: Any) -> str:
        """A current access token, refreshing expired ADC credentials under the lock."""
        with refresh_lock:
            if not credentials.valid:
                credentials.refresh(Request())
            access_token = credentials.token
        if not isinstance(access_token, str) or not access_token:
            raise RefreshError("ADC credentials did not provide an access token")
        return access_token

    @staticmethod
    def _generate_signed_url(
        blob: Any,
        credentials: Credentials,
        refresh_lock: Any,
        signing_service_account: str,
        expires_seconds: int,
        method: str = "GET",
        headers: dict[str, str] | None = None,
    ) -> str:
        access_token = GcsStorage._fresh_token(credentials, refresh_lock)
        return str(
            blob.generate_signed_url(
                version="v4",
                expiration=timedelta(seconds=expires_seconds),
                method=method,
                headers=headers,
                service_account_email=signing_service_account,
                access_token=access_token,
            )
        )

    async def url_for(self, digest: str, *, expires_seconds: int = 900) -> str:
        return await self._signed_url(
            self._bucket.blob(_key_for(digest)), expires_seconds
        )

    async def _signed_url(
        self,
        blob: Any,
        expires_seconds: int,
        method: str = "GET",
        headers: dict[str, str] | None = None,
    ) -> str:
        """A V4 URL for *method* on *blob*, signed through IAM, at most 15 minutes."""
        signing_service_account = self._signing_service_account
        if not (signing_service_account or "").strip():
            raise ValueError("GCS signed URLs require signing_service_account")
        credentials = self._credentials
        if credentials is None:
            raise RefreshError("GCS signed URLs require ADC credentials")
        ttl = max(1, min(900, expires_seconds))
        return await self._call(
            self._generate_signed_url,
            blob,
            credentials,
            self._credential_refresh,
            signing_service_account,
            ttl,
            method,
            headers,
        )

    def _staged_blob(self, name: str, version: str | None = None) -> Any:
        """Staging object *name* under the swept `staging/` prefix, at generation
        *version* when one is given."""
        if not name or not name.replace("-", "").isalnum():
            raise ValueError(f"staging name must be letters, digits and dashes: {name}")
        generation = None if version is None else int(version)
        return self._bucket.blob(f"staging/uploads/{name}", generation=generation)

    async def upload_url(
        self, name: str, *, size: int, expires_seconds: int = 900
    ) -> str | None:
        """A signed PUT of exactly *size* bytes. The size header is honoured on a PUT
        alone, so no resumable session, whose start ignores it, is signed."""
        return await self._signed_url(
            self._staged_blob(name),
            expires_seconds,
            "PUT",
            {"x-goog-content-length-range": f"{size},{size}"},
        )

    async def put_staged(self, name: str, reader: IO[bytes], *, size: int) -> None:
        """Upload *size* bytes of *reader* to the staging object, any earlier copy
        deleted first so the write keeps the bucket's create-only rule."""
        blob = self._staged_blob(name)
        await self._delete_staging(blob)
        hashing = HashingReader(reader)
        async with self._operations:
            await run_blocking(
                blob.upload_from_file,
                hashing,
                size=size,
                if_generation_match=0,
                timeout=_TIMEOUT,
                retry=None,
            )
        trailing: bytes = await asyncio.to_thread(reader.read, 1)
        if hashing.size != size or trailing:
            raise CorruptObject("stream length does not match its declared size")

    def open_staged(self, name: str) -> StagedObject:
        """The staging object's current generation as a stream, a chunk per request."""
        blob = self._staged_blob(name)
        for attempt in range(_MAX_ATTEMPTS):
            try:
                blob.reload(timeout=_TIMEOUT, retry=None)
                break
            except (NotFound, FileNotFoundError) as exc:
                raise FileNotFoundError(f"nothing staged as {name}") from exc
            except Exception as exc:
                if not _transient(exc) or attempt + 1 == _MAX_ATTEMPTS:
                    raise
                time.sleep(_backoff_delay(attempt))
        # The reloaded handle carries its generation, so every range is read from it.
        what = f"staged upload {name} at the version first read"
        reader = _OneGeneration(
            lambda start, end: self._fetch_blob_range(blob, what, start, end),
            int(blob.size or 0),
        )
        return StagedObject(cast("BinaryIO", reader), str(blob.generation))

    async def publish_staged(
        self, name: str, *, version: str, digest: str, size: int, md5: str
    ) -> StoredObject:
        """Rewrite generation *version* of the staging object to its content address:
        the client can still write the object, so the one read back is named."""
        staging = self._staged_blob(name, version)
        try:
            await self._publish_staged(staging, digest, size, md5)
        except (NotFound, FileNotFoundError) as exc:
            raise CorruptObject("the staged upload changed after it was read") from exc
        return StoredObject(digest=digest, size_bytes=size)

    async def drop_staged(self, name: str, *, version: str) -> None:
        """Delete generation *version* of the staging object; a refusal is logged."""
        await self._delete_staging(self._staged_blob(name, version))

    async def clear_staged(self, prefix: str) -> None:
        """Delete every generation staged under *prefix*; a refused listing or delete
        is logged and left for the sweep."""
        folder = self._staged_blob(prefix).name

        def staged() -> list[Any]:
            """Every generation of each staging object named from the prefix."""
            return list(
                self._client.list_blobs(
                    self._bucket, prefix=folder, versions=True, timeout=_TIMEOUT
                )
            )

        try:
            blobs = await self._call(staged)
        except Forbidden as exc:
            _logger.warning("staged uploads %s* kept: listing refused: %s", folder, exc)
            return
        await asyncio.gather(*(self._delete_staging(blob) for blob in blobs))
