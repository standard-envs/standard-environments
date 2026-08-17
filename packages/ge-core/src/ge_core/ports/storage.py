"""Object storage port.

Task bundles are content-addressed blobs (SPEC 2, 7.1 category C): the digest is
the identity, so storage never needs mutation or versioning of its own. Harbor
already uses `sha256:<hex>` in DatasetTaskRef, and we use the same string form so
digests are comparable across the two systems without translation.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import BaseModel


class StoredObject(BaseModel):
    """A blob addressed by content digest."""

    digest: str  # "sha256:<hex>" -- matches Harbor's DatasetTaskRef.digest
    size_bytes: int
    content_type: str | None = None


@runtime_checkable
class ObjectStorage(Protocol):
    """Content-addressed blob store.

    Implementations must be idempotent on write: storing identical bytes twice
    yields the same digest and stores once. Callers rely on that for dedup of
    task bundles and trial artifacts.
    """

    async def put_bytes(
        self, data: bytes, *, content_type: str | None = None
    ) -> StoredObject: ...

    async def put_dir(self, source: Path) -> StoredObject:
        """Archive a directory and store it. Returns the archive's digest."""
        ...

    async def get_bytes(self, digest: str) -> bytes: ...

    async def extract_dir(self, digest: str, target: Path) -> None:
        """Unpack a stored archive into `target`."""
        ...

    async def exists(self, digest: str) -> bool: ...

    async def iter_digests(self, prefix: str = "") -> AsyncIterator[str]: ...

    def url_for(self, digest: str, *, expires_seconds: int = 3600) -> str:
        """A retrieval URL. Local impl returns a file:// path; GCS returns a
        signed URL. Anything user-facing must go through this, never a raw path.
        """
        ...
