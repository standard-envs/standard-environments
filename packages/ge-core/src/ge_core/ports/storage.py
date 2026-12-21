"""Object storage port.

Task bundles are content-addressed blobs (SPEC 2, 7.1 category C): the digest is
the identity, so storage never needs mutation or versioning of its own. Harbor
already uses `sha256:<hex>` in DatasetTaskRef, and we use the same string form so
digests are comparable across the two systems without translation.
"""

from __future__ import annotations

from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import IO, BinaryIO, Protocol, runtime_checkable

from pydantic import BaseModel

from ge_core.layer_manifest import LayerEntry
from ge_core.storage_stream import STREAM_CHUNK_BYTES

MAX_MATERIALISATION_LOGICAL_SIZE_BYTES = 256 * 1024**3


def enforce_materialisation_logical_size(sizes: Iterable[int]) -> None:
    """Apply the storage-port limit before any layer blob is materialised."""
    if sum(sizes) > MAX_MATERIALISATION_LOGICAL_SIZE_BYTES:
        raise ValueError("layered directory exceeds 256 GiB logical size")


class StoredObject(BaseModel):
    """A blob addressed by content digest."""

    digest: str  # "sha256:<hex>" -- matches Harbor's DatasetTaskRef.digest
    size_bytes: int
    content_type: str | None = None


@dataclass(frozen=True)
class StagedObject:
    """A staging object as it was when opened: a blocking, unverified stream of its
    bytes and the version they are, which `publish_staged` copies and no other."""

    stream: BinaryIO
    version: str


@runtime_checkable
class GenerationVerifiedStorage(Protocol):
    """A store that can bind verified bytes to an immutable live generation."""

    @property
    def generation_namespace(self) -> str:
        """Identity of the CAS bucket and key namespace."""
        ...

    @property
    def upload_concurrency(self) -> int:
        """How many objects a caller may have in flight at once, at least 1."""
        ...

    async def object_generations(
        self, expected_sizes: Mapping[str, int]
    ) -> dict[str, int] | None:
        """Return live generations, or None for a missing or wrong-sized object."""
        ...

    def open_generation_reader(
        self, digest: str, *, expected_size: int, generation: int
    ) -> BinaryIO:
        """Verify one live generation, refusing replacement during the read."""
        ...


@runtime_checkable
class InventoryStorage(GenerationVerifiedStorage, Protocol):
    """An adapter supporting partial generation reads and scoped upload receipts."""

    @property
    def upload_attempts(self) -> int:
        """Total attempts when a publication manages its own backoff."""
        ...

    def single_attempt(self) -> AbstractContextManager[None]:
        """Delegate transport retries for this upload to the inventory worker."""
        ...

    def is_transient(self, error: BaseException) -> bool:
        """Identify transport failures eligible for a later attempt."""
        ...

    async def available_generations(
        self, expected_sizes: Mapping[str, int]
    ) -> dict[str, int]:
        """Omit missing keys. Raise CorruptObject for wrong sizes. Propagate errors."""
        ...

    def upload_receipts(
        self, record: Callable[[str, int], Awaitable[None]]
    ) -> AbstractContextManager[None]:
        """Await record(digest, full_size) even on reuse and propagate its errors.
        Include tasks spawned within this context."""
        ...


type ObjectFileIdentity = tuple[int, int, int, int, int]


@runtime_checkable
class FileIdentityStorage(Protocol):
    """A file-backed store that can detect changes between inventory reads."""

    async def object_identities(
        self, expected_sizes: Mapping[str, int]
    ) -> dict[str, ObjectFileIdentity] | None:
        """Return identities of live files, or None for an invalid object."""
        ...


@runtime_checkable
class ObjectStorage(Protocol):
    """Content-addressed blob store.

    Implementations must be idempotent on write: storing identical bytes twice
    yields the same digest and stores once. Callers rely on that for dedup of
    task bundles and trial artifacts.
    """

    async def put_bytes(
        self,
        data: bytes,
        *,
        content_type: str | None = None,
        newly_stored: bool = False,
    ) -> StoredObject:
        """With newly_stored, only the writer that created the blob reports its size."""
        ...

    async def put_file(
        self,
        source: Path,
        *,
        expected_digest: str,
        content_type: str | None = None,
    ) -> StoredObject:
        """Stream one verified regular file into CAS at its expected SHA-256.

        For a standalone inventory object, or a bundle prepared ahead of the
        Postgres transaction that indexes it, the caller already knows the
        digest it expects -- so this checks the source against it before
        publication and again after, and never buys that check by holding the
        whole file in memory. A digest that does not match is refused before
        anything is written; a source that changes while the write is in
        flight is refused too, so a caller never gets back a receipt for
        content it did not actually stage.

        **`source` must be a private, stable file the caller owns**: no other
        writer may touch it for the duration of the call. Adapters stream
        directly from it rather than from a copy, so the refusal above
        protects the *caller* and not the store. On a generation-guarded
        backend a same-size mutation that lands during a winning create leaves
        an object whose bytes do not hash to the key it was written under --
        immutable, never acknowledged, and with no deletion path, so that
        digest is thereafter unusable in that bucket even for a later upload
        of the true content. Callers that stage their own private copy (as
        `put_dir` and `put_dir_layered` do internally) already satisfy this;
        callers handing over a path another process can write do not.
        """
        ...

    async def put_dir(
        self, source: Path, *, overrides: Mapping[str, bytes] | None = None
    ) -> StoredObject:
        """Archive the tree, substituting bytes for named files as it streams."""
        ...

    async def put_dir_layered(
        self, source: Path, *, resolve_links: bool = False
    ) -> StoredObject:
        """Store a directory as per-file blobs plus a manifest (SPEC 12, D23).

        A link or special file is refused unless *resolve_links* (run trees pass it):
        then a link `layered_source` admits stores its file, the rest left out.

        The returned digest addresses the *manifest*, so a bundle still has one
        address. `size_bytes` is bytes NEWLY stored, not bundle size: the second
        task sharing a world reports near zero, and summing the field across an
        import gives the store's real growth rather than the corpus's logical
        size.

        Part of the port rather than one adapter's extra, because the cloud
        implementation must answer it too -- and a caller that reaches past the
        protocol to a concrete class is how a config change turns back into a
        rewrite.
        """
        ...

    async def materialise_dir(
        self,
        digest: str,
        target: Path,
        *,
        select: Callable[[LayerEntry], bool] | None = None,
    ) -> None:
        """Rebuild a directory from a layer manifest; with *select*, only the
        chosen entries, never reading another entry's blob (445).

        Must round-trip: `archive_dir(materialised)` equals the archive of the
        original, byte for byte. Without that, what a buyer receives depends on
        how we happened to store it. Implementations reject manifests whose
        declared logical file size exceeds
        `MAX_MATERIALISATION_LOGICAL_SIZE_BYTES` before materialising any layer.
        """
        ...

    async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
        """Read at most the leading bytes needed to identify an object format."""
        ...

    def open_reader(
        self,
        digest: str,
        *,
        expected_size: int,
        chunk_bytes: int = STREAM_CHUNK_BYTES,
    ) -> BinaryIO:
        """A blocking stream of one object that raises `CorruptObject` at end of
        stream on a size or digest mismatch; use it inside `asyncio.to_thread`."""
        ...

    def read_range(self, digest: str, start: int, end: int) -> bytes:
        """Bytes *start* through *end* of one object, unverified, for a preview
        window; blocking, like `open_reader`."""
        ...

    async def sweep_staging(self, *, older_than: timedelta) -> int:
        """Delete staging objects older than *older_than* that a crashed
        `put_stream` left; returns how many were deleted."""
        ...

    async def put_stream(
        self,
        reader: IO[bytes],
        *,
        size: int,
        content_type: str | None = None,
    ) -> StoredObject:
        """Store *size* bytes read from *reader* at their content address without
        a local file; the reader is consumed exactly once."""
        ...

    async def upload_url(
        self, name: str, *, size: int, expires_seconds: int = 900
    ) -> str | None:
        """A signed URL for one PUT of exactly *size* bytes to staging object *name*;
        None when the store signs nothing and the API takes the bytes."""
        ...

    async def put_staged(self, name: str, reader: IO[bytes], *, size: int) -> None:
        """Write exactly *size* bytes of *reader* as staging object *name*, replacing
        any earlier copy; a longer or shorter stream raises `CorruptObject`."""
        ...

    def open_staged(self, name: str) -> StagedObject:
        """Staging object *name* at its current version; `FileNotFoundError` when
        nothing is staged under it, also from a read after the object was replaced."""
        ...

    async def publish_staged(
        self, name: str, *, version: str, digest: str, size: int, md5: str
    ) -> StoredObject:
        """Copy *version* of staging object *name*, read back as *digest*, to its
        content address; `CorruptObject` when the object is no longer that version."""
        ...

    async def drop_staged(self, name: str, *, version: str) -> None:
        """Delete *version* of staging object *name*; one already gone is left."""
        ...

    async def clear_staged(self, prefix: str) -> None:
        """Delete every staging object whose name starts with *prefix*, at every
        version; one the store refuses to list or delete is left to the sweep."""
        ...

    async def extract_dir(self, digest: str, target: Path) -> None:
        """Unpack a stored archive into `target`."""
        ...

    @property
    def upload_concurrency(self) -> int:
        """How many objects a caller may have in flight at once, at least 1."""
        ...

    async def exists(self, digest: str) -> bool: ...

    async def all_exist(
        self, digests: Sequence[str], *, expected_sizes: Mapping[str, int] | None = None
    ) -> bool:
        """Check stored metadata. If supplied, `expected_sizes` must cover every digest.
        Return false for absence or size mismatch. Raise when metadata is inconclusive.
        """
        ...

    async def stat(self, digest: str) -> int:
        """The stored object's byte size. Raises `FileNotFoundError` if absent."""
        ...

    async def delete(self, digest: str) -> bool:
        """Remove one object by digest. True if it existed, false if it was
        already gone. Never a prefix delete -- one object, one call (459)."""
        ...

    def iter_digests(self, prefix: str = "") -> AsyncIterator[str]: ...

    def is_transient(self, error: BaseException) -> bool:
        """True for a failure reaching the store that a later retry may get past;
        callers ask this instead of naming a backend's exception types."""
        ...

    async def url_for(self, digest: str, *, expires_seconds: int = 900) -> str:
        """A retrieval URL. Local impl returns a file:// path; GCS returns a
        signed URL capped at 15 minutes. Anything user-facing must go through
        this, never a raw path.
        """
        ...
