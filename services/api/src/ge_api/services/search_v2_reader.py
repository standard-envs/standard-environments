"""Serve a validated Benchmark and Task index pair under a per-request lease."""

from __future__ import annotations

import asyncio
import os
import shutil
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

import tantivy
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.search_v2_build import (
    RebuildReason,
    SearchV2Manifest,
    incompatible_format,
    needs_rebuild,
    search_v2_pair_directory,
    search_v2_schema,
)
from ge_api.services.search_v2_projection import SearchSurface
from ge_api.services.search_v2_revisions import (
    SearchV2Revisions,
    read_search_v2_revisions,
)
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import SMALL_OBJECT_BYTES, TooLarge
from ge_core.thread_work import joined, shielded_thread


class SearchV2Unavailable(HTTPException):
    """No validated pair is available to serve this search."""

    def __init__(self) -> None:
        """Tell callers they can retry when a generation loads."""
        super().__init__(503, "Search is unavailable right now. Try again soon.")


@dataclass(frozen=True, slots=True)
class SearchV2Binding:
    """The index and access portion of a continuation cursor."""

    manifest_digest: str
    content_generation: int
    access_generation: int


@dataclass(frozen=True, slots=True)
class SearchV2RequestRevision:
    """The served revision and the reason a future build is needed, if any."""

    binding: SearchV2Binding
    rebuild_reason: RebuildReason | None

    def accepts(self, cursor: SearchV2Binding) -> bool:
        """Compare revisions independently of the caller's query and viewer checks."""
        return self.binding == cursor


@dataclass(frozen=True, slots=True, eq=False)
class SearchV2Generation:
    """One extraction, distinct even from another copy of the same manifest."""

    path: Path
    manifest_digest: str
    manifest: SearchV2Manifest
    benchmark: tantivy.Index
    task: tantivy.Index

    async def read_revision(self, session: AsyncSession) -> SearchV2RequestRevision:
        """Bind this pair to live access for a first or continuation page."""
        return self.bind_revision(await read_search_v2_revisions(session))

    def bind_revision(self, live: SearchV2Revisions) -> SearchV2RequestRevision:
        """Use the same live snapshot for cursor binding and stored evidence checks."""
        return SearchV2RequestRevision(
            SearchV2Binding(
                self.manifest_digest,
                self.manifest.content_generation,
                live.access_generation,
            ),
            needs_rebuild(self.manifest, live),
        )


def _read_manifest(storage: ObjectStorage, digest: str, size: int) -> SearchV2Manifest:
    """Read the small JSON object to verified EOF before trusting its fields."""
    if size > SMALL_OBJECT_BYTES:
        raise TooLarge("Search manifest exceeds the small object limit")
    with storage.open_reader(digest, expected_size=size) as stream:
        manifest = SearchV2Manifest.model_validate_json(stream.read(), strict=True)
    if reason := incompatible_format(manifest):
        raise ValueError(reason)
    return manifest


def _file_bytes(root: Path) -> int:
    """Count files left on disk, including leftovers from unsuccessful cleanup."""
    total = 0
    with os.scandir(root) as entries:
        for entry in entries:
            # A concurrent last lease may remove its files during the scan.
            with suppress(FileNotFoundError):
                if entry.is_dir(follow_symlinks=False):
                    total += _file_bytes(Path(entry.path))
                else:
                    total += entry.stat(follow_symlinks=False).st_size
    return total


def _open_pair(
    path: Path, digest: str, manifest: SearchV2Manifest
) -> SearchV2Generation:
    """Check the unpacked footprint and both indexes before publishing either."""
    if _file_bytes(path) != manifest.unpacked_bytes:
        raise ValueError("Search manifest unpacked_bytes does not match the archive")

    def open_index(surface: SearchSurface, count: int) -> tantivy.Index:
        """Check the loaded schema and live document count against the writer."""
        index = tantivy.Index.open(str(path / surface.value))
        index.reload()
        if index.schema != search_v2_schema(surface):
            raise ValueError(f"Unexpected {surface.value} schema")
        if index.searcher().num_docs != count:
            raise ValueError(
                f"Search manifest {surface.value}_count does not match the index"
            )
        return index

    return SearchV2Generation(
        path,
        digest,
        manifest,
        open_index(SearchSurface.BENCHMARK, manifest.benchmark_count),
        open_index(SearchSurface.TASK, manifest.task_count),
    )


@dataclass
class _Lease:
    """Retain the pair directory until the holder and its readers release it."""

    cleanup: AsyncExitStack
    references: int = 1


class SearchV2Holder:
    """Serialize replacements while searches keep using the previous pair."""

    def __init__(
        self,
        storage: ObjectStorage,
        root: Path,
        *,
        budget_bytes: int | None = None,
    ) -> None:
        """Use a dedicated scratch root for extracted generations."""
        self._storage = storage
        self._root = root
        self._budget_bytes = budget_bytes
        self._loading = asyncio.Lock()
        self._active: SearchV2Generation | None = None
        self._leases: dict[SearchV2Generation, _Lease] = {}
        self._closed = False

    def current(self) -> SearchV2Generation:
        """Inspect the active reference. Use acquire to keep files across awaits."""
        if self._active is None:
            raise SearchV2Unavailable()
        return self._active

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[SearchV2Generation]:
        """Pin the current pair until this search exits, including on cancellation."""
        pair = self.current()
        self._leases[pair].references += 1
        try:
            yield pair
        finally:
            await self._release(pair)

    async def _release(self, pair: SearchV2Generation) -> None:
        """Start cleanup when the holder and every reader release the pair."""
        lease = self._leases[pair]
        lease.references -= 1
        if not lease.references:
            del self._leases[pair]
            await lease.cleanup.aclose()

    async def load(self, manifest_digest: str) -> None:
        """Install a compatible pair unless it is already active or behind it."""
        async with self._loading:
            if self._closed:
                raise SearchV2Unavailable()
            previous = self._active
            if previous is not None and previous.manifest_digest == manifest_digest:
                return
            size = await self._storage.stat(manifest_digest)
            manifest = await shielded_thread(
                _read_manifest, self._storage, manifest_digest, size
            )
            if (
                previous is not None
                and manifest.content_generation < previous.manifest.content_generation
            ):
                return

            incoming = manifest.unpacked_bytes + await self._storage.stat(
                manifest.artifact_digest
            )
            async with AsyncExitStack() as cleanup:
                target = await cleanup.enter_async_context(
                    search_v2_pair_directory(self._root)
                )
                if self._budget_bytes is not None:
                    retained = await shielded_thread(_file_bytes, self._root)
                    if incoming + retained > self._budget_bytes:
                        raise TooLarge("Search index pair exceeds the scratch budget")
                if incoming > shutil.disk_usage(self._root).free:
                    raise TooLarge(
                        "Insufficient scratch space for the search index pair"
                    )

                await joined(
                    asyncio.create_task(
                        self._storage.extract_dir(manifest.artifact_digest, target)
                    )
                )
                fresh = await shielded_thread(
                    _open_pair, target, manifest_digest, manifest
                )
                self._leases[fresh] = _Lease(cleanup.pop_all())
            self._active = fresh
            if previous is not None:
                await self._release(previous)

    async def close(self) -> None:
        """Stop accepting new searches and retire the active pair."""
        async with self._loading:
            self._closed = True
            previous, self._active = self._active, None
            if previous is not None:
                await self._release(previous)
