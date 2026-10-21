"""The file tree of one published task, read from its layer manifest.

**Nothing is materialised.** A task's contents are fully described by the layer
manifest `tasks.archive_digest` addresses -- paths, sizes, modes, and per-file
digests -- so browsing a 480-task corpus costs one small object read per task
rather than one bundle extraction. A selected text file is then read directly
from its per-file digest. This stays beside `task_workspace.read_task_workspace`,
which materialises a full working directory for execution.

**`archive_digest` is an address, not a format.** `services.gate` documents the
store as holding either a gzip tarball (`put_dir`) or a layer manifest
(`put_dir_layered`) under that column, and works out which by trying the
manifest form first. A tarball has no tree to page through without extracting
it, so this refuses rather than quietly falling back to the expensive path --
the caller gets a sentence saying the bundle predates layered storage instead
of a request that takes a minute and looks like a hang.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from threading import Lock
from uuid import UUID
from weakref import ReferenceType, WeakKeyDictionary, ref

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.async_tasks import gather_without_cancelling
from ge_api.db.tables import Task
from ge_api.services.authoring import (
    MAX_FILE_BYTES,
    MAX_MANIFEST_BYTES,
    MAX_TREE_ENTRIES,
)
from ge_api.services.visibility import visible_to
from ge_core.layer_manifest import (
    LayerEntry,
    LayerManifestError,
    decode_layer_manifest,
    digest_bytes,
)
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import read_entry

MAX_CONCURRENT_MANIFEST_READS = 8
MAX_CONCURRENT_MANIFEST_DECODES = 1
_manifest_semaphores: WeakKeyDictionary[
    asyncio.AbstractEventLoop,
    tuple[ReferenceType[asyncio.Semaphore], ReferenceType[asyncio.Semaphore]],
] = WeakKeyDictionary()
_manifest_semaphore_lock = Lock()


class TaskTreeError(Exception):
    """Base class for the two ways reading a task tree fails."""


class TaskTreeNotFound(TaskTreeError, LookupError):
    """No such task, or none this principal may read.

    One class for both, deliberately -- `get_task` collapses them the same way
    and for the same reason: telling a stranger a task exists but is not theirs
    leaks the existence of unreleased work.
    """


class TaskTreeUnavailable(TaskTreeError):
    """The task is visible but its tree cannot be read.

    Three causes, all of them facts about storage rather than about the
    request: the bundle was never uploaded, the store cannot serve raw bytes,
    or the stored object is a tarball rather than a layer manifest.
    """


class TaskFileNotFound(TaskTreeError, LookupError):
    """The visible task's immutable manifest has no file at this path."""


class TaskFileUnsupported(TaskTreeError):
    """The selected manifest entry cannot be rendered as bounded UTF-8 text."""


class TaskFileTooLarge(TaskTreeError):
    """The selected file exceeds the bounded preview response."""


@dataclass(frozen=True, slots=True)
class TaskTreeEntry:
    """One manifest entry, projected for the wire.

    `mode` is the text spelling the manifest itself stores (`"0644"` /
    `"0755"`), not the integer the decoder returns. JSON has no octal literal,
    so an integer would arrive at a client as `420` and every consumer would
    need to know to reformat it.
    """

    path: str
    directory: bool
    digest: str | None
    size_bytes: int | None
    mode: str | None


@dataclass(frozen=True, slots=True)
class TaskFile:
    """One verified UTF-8 file read through its task's immutable manifest."""

    path: str
    content: str
    digest: str
    size_bytes: int
    mode: str


def project_entries(entries: tuple[LayerEntry, ...]) -> tuple[TaskTreeEntry, ...]:
    """The manifest entries as wire tree entries, sorted by path."""
    return tuple(
        TaskTreeEntry(
            path=entry.path,
            directory=entry.directory,
            digest=entry.digest,
            size_bytes=entry.size,
            # A directory carries no file metadata by construction -- the
            # encoder refuses one that does -- so the null is the manifest's
            # own answer rather than a value this dropped.
            mode=None if entry.mode is None else f"{entry.mode:04o}",
        )
        for entry in sorted(entries, key=lambda item: item.path)
    )


def _decode_entries(
    raw: bytes, archive_digest: str, subject: str
) -> tuple[LayerEntry, ...]:
    """Validate one content-addressed layer manifest off the event loop."""
    if len(raw) > MAX_MANIFEST_BYTES:
        raise TaskTreeUnavailable(f"{subject} manifest exceeds 16 MiB")
    if digest_bytes(raw) != archive_digest:
        raise TaskTreeUnavailable(
            f"{subject} manifest does not match its content address"
        )
    try:
        entries = decode_layer_manifest(raw)
    except LayerManifestError as exc:
        # The tarball case lands here: `put_dir` stored gzip under this digest
        # and the JSON parse is how that announces itself.
        raise TaskTreeUnavailable(
            f"{subject} bundle is not stored as a layer manifest, so it has no "
            f"browsable tree ({exc})"
        ) from exc
    if len(entries) > MAX_TREE_ENTRIES:
        raise TaskTreeUnavailable(f"{subject} tree has too many entries")
    return entries


def _manifest_capacity_error() -> TaskTreeUnavailable:
    """Refuse an aggregate transfer without returning partial manifests."""
    return TaskTreeUnavailable(
        "Task manifest reads exceed synchronous transfer capacity"
    )


def _manifest_semaphores_for_loop() -> tuple[asyncio.Semaphore, asyncio.Semaphore]:
    """Reuse live slots without the registry retaining their event loop."""
    loop = asyncio.get_running_loop()
    with _manifest_semaphore_lock:
        references = _manifest_semaphores.get(loop)
        if references is not None:
            reads, decodes = references[0](), references[1]()
            if reads is not None and decodes is not None:
                return reads, decodes
        reads = asyncio.Semaphore(MAX_CONCURRENT_MANIFEST_READS)
        decodes = asyncio.Semaphore(MAX_CONCURRENT_MANIFEST_DECODES)
        _manifest_semaphores[loop] = ref(reads), ref(decodes)
        return reads, decodes


async def _read_manifest(
    storage: ObjectStorage, digest: str, subject: str, max_bytes: int
) -> tuple[tuple[LayerEntry, ...], int]:
    """Admit before fetching raw bytes and drain owned work before releasing."""
    semaphores = _manifest_semaphores_for_loop()
    async with semaphores[0]:
        (result,) = await gather_without_cancelling(
            [_fetch_manifest(storage, digest, subject, max_bytes)]
        )
        if isinstance(result, BaseException):
            raise result
        return result


async def _fetch_manifest(
    storage: ObjectStorage, digest: str, subject: str, max_bytes: int
) -> tuple[tuple[LayerEntry, ...], int]:
    """Read and validate one manifest within its reserved transfer allowance."""
    try:
        raw = await storage.get_prefix(digest, max_bytes + 1)
    except (FileNotFoundError, OSError) as exc:
        raise TaskTreeUnavailable(f"{subject} bundle is unavailable") from exc
    if max_bytes < MAX_MANIFEST_BYTES and len(raw) > max_bytes:
        raise _manifest_capacity_error()
    semaphores = _manifest_semaphores_for_loop()
    async with semaphores[1]:
        entries = await asyncio.to_thread(_decode_entries, raw, digest, subject)
    return entries, len(raw)


async def read_manifest(
    storage: ObjectStorage, digest: str, *, subject: str = "task"
) -> tuple[LayerEntry, ...]:
    """The verified entries of the layer manifest at *digest*; *subject* names
    the tree in errors."""
    entries, _ = await _read_manifest(storage, digest, subject, MAX_MANIFEST_BYTES)
    return entries


async def _read_manifest_batch(
    storage: ObjectStorage, digests: list[str], max_bytes: int
) -> list[tuple[tuple[LayerEntry, ...], int] | BaseException]:
    """Read one bounded batch of immutable manifests and drain its decoder threads."""
    return await gather_without_cancelling(
        [_read_manifest(storage, digest, "task", max_bytes) for digest in digests]
    )


async def read_visible_task_digest(
    session: AsyncSession,
    principal: Principal,
    task_id: UUID,
) -> str:
    """The immutable manifest address of a task *principal* can see."""
    task = await session.scalar(
        sa.select(Task).where(Task.task_id == task_id, visible_to(principal))
    )
    if task is None:
        raise TaskTreeNotFound(f"no task {task_id}")
    if task.archive_digest is None:
        raise TaskTreeUnavailable("task bundle is indexed but absent from storage")
    return task.archive_digest


async def read_visible_task_manifest(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    task_id: UUID,
) -> tuple[LayerEntry, ...]:
    """The manifest of a task *principal* can see, refused otherwise."""
    digest = await read_visible_task_digest(session, principal, task_id)
    return await read_manifest(storage, digest)


@dataclass
class ManifestReadBudget:
    """Cache verified manifests and files within an optional transfer allowance."""

    remaining: int | None = None
    manifests: dict[str, tuple[LayerEntry, ...]] = field(default_factory=dict)
    files: dict[str, bytes] = field(default_factory=dict)

    async def read_file(
        self, storage: ObjectStorage, entry: LayerEntry, *, max_bytes: int
    ) -> bytes:
        """Read and cache verified file bytes within this transfer allowance."""
        assert entry.digest is not None and entry.size is not None
        if entry.size > max_bytes:
            raise TaskTreeUnavailable(f"task file {entry.path} exceeds its size cap")
        if entry.digest not in self.files:
            if self.remaining is not None and entry.size + 1 > self.remaining:
                raise _manifest_capacity_error()
            if self.remaining is not None:
                self.remaining -= entry.size + 1
            try:
                raw = await read_entry(storage, entry, cap=max_bytes)
            except (OSError, ValueError) as exc:
                raise TaskTreeUnavailable(
                    f"task file {entry.path} is unavailable or corrupt"
                ) from exc
            if self.remaining is not None:
                self.remaining += entry.size + 1 - len(raw)
            self.files[entry.digest] = raw
        raw = self.files[entry.digest]
        if len(raw) > max_bytes:
            raise TaskTreeUnavailable(f"task file {entry.path} exceeds its size cap")
        if len(raw) != entry.size:
            raise TaskTreeUnavailable(
                f"task file {entry.path} does not match its recorded size"
            )
        return raw

    async def read_files(
        self,
        storage: ObjectStorage,
        entries: Sequence[LayerEntry],
        *,
        max_bytes: int,
    ) -> None:
        """Prefetch unique files in batches that fit the reserved transfer allowance."""
        unique = {
            entry.digest: entry for entry in entries if entry.digest not in self.files
        }
        pending = list(unique.values())
        start = 0
        while start < len(pending):
            batch = pending[start : start + MAX_CONCURRENT_MANIFEST_READS]
            if self.remaining is not None:
                while (
                    len(batch) > 1
                    and sum((entry.size or 0) + 1 for entry in batch) > self.remaining
                ):
                    batch.pop()
            results = await gather_without_cancelling(
                [self.read_file(storage, entry, max_bytes=max_bytes) for entry in batch]
            )
            for result in results:
                if isinstance(result, BaseException):
                    raise result
            start += len(batch)
        for entry in entries:
            await self.read_file(storage, entry, max_bytes=max_bytes)

    async def read(
        self, storage: ObjectStorage, digests: Sequence[str]
    ) -> dict[str, tuple[LayerEntry, ...]]:
        """Read uncached digests within the remaining aggregate transfer allowance."""
        unique = [
            digest for digest in dict.fromkeys(digests) if digest not in self.manifests
        ]
        start = 0
        while start < len(unique):
            count = MAX_CONCURRENT_MANIFEST_READS
            if self.remaining is not None:
                if self.remaining <= 1:
                    raise _manifest_capacity_error()
                count = min(count, max(1, self.remaining // (MAX_MANIFEST_BYTES + 1)))
            batch = unique[start : start + count]
            allowance = MAX_MANIFEST_BYTES
            if self.remaining is not None:
                allowance = min(allowance, self.remaining // len(batch) - 1)
            results = await _read_manifest_batch(storage, batch, allowance)
            for digest, result in zip(batch, results, strict=True):
                if isinstance(result, BaseException):
                    raise result
                entries, size = result
                if self.remaining is not None:
                    self.remaining -= size
                self.manifests[digest] = entries
            start += len(batch)
        return {digest: self.manifests[digest] for digest in digests}


async def read_visible_task_manifests(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    task_ids: Sequence[UUID],
    *,
    budget: ManifestReadBudget | None = None,
) -> dict[UUID, tuple[LayerEntry, ...]]:
    """Authorize tasks in one query, then read unique manifests in bounded batches."""
    if not task_ids:
        return {}
    rows = await session.execute(
        sa.select(Task.task_id, Task.archive_digest).where(
            Task.task_id == sa.any_(sa.literal(list(task_ids), sa.ARRAY(sa.Uuid))),
            visible_to(principal),
        )
    )
    digests = {task_id: digest for task_id, digest in rows}
    for task_id in task_ids:
        if task_id not in digests:
            raise TaskTreeNotFound(f"no task {task_id}")
        if digests[task_id] is None:
            raise TaskTreeUnavailable("task bundle is indexed but absent from storage")
    valid_digests = {
        task_id: digest for task_id, digest in digests.items() if digest is not None
    }
    manifests = await (budget or ManifestReadBudget()).read(
        storage, list(valid_digests.values())
    )
    return {task_id: manifests[digest] for task_id, digest in valid_digests.items()}


async def read_task_tree(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    task_id: UUID,
) -> tuple[TaskTreeEntry, ...]:
    """Every manifest entry for one visible task, sorted by path."""
    return project_entries(
        await read_visible_task_manifest(session, storage, principal, task_id)
    )


def requested_manifest_path(raw: str, subject: str) -> str:
    """*raw* as a clean relative path, refused otherwise."""
    path = PurePosixPath(raw)
    if (
        not raw
        or "\\" in raw
        or "\x00" in raw
        or path.is_absolute()
        or raw != path.as_posix()
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise TaskFileNotFound(f"{subject} has no file at that path")
    return raw


async def read_task_file(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    task_id: UUID,
    raw_path: str,
) -> TaskFile:
    """Read one bounded text blob after authorizing through its task manifest."""
    path = requested_manifest_path(raw_path, "task")
    entries = await read_visible_task_manifest(session, storage, principal, task_id)
    return await read_manifest_file(storage, entries, path)


async def read_manifest_file(
    storage: ObjectStorage,
    entries: tuple[LayerEntry, ...],
    raw_path: str,
    *,
    subject: str = "task",
    max_bytes: int = MAX_FILE_BYTES,
) -> TaskFile:
    """One bounded, verified UTF-8 file of an already authorized manifest."""
    path = requested_manifest_path(raw_path, subject)
    entry = next((item for item in entries if item.path == path), None)
    if entry is None:
        raise TaskFileNotFound(f"{subject} has no file {path}")
    if entry.directory:
        raise TaskFileUnsupported(f"{path} is a directory, not a text file")
    assert (
        entry.digest is not None and entry.size is not None and entry.mode is not None
    )
    if entry.size > max_bytes:
        raise TaskFileTooLarge(
            f"{subject} file {path} exceeds {max_bytes // (1024 * 1024)} MiB"
        )
    try:
        raw = await storage.get_prefix(entry.digest, entry.size + 1)
    except (FileNotFoundError, OSError, ValueError) as exc:
        raise TaskTreeUnavailable(f"{subject} file {path} is unavailable") from exc
    if len(raw) != entry.size or digest_bytes(raw) != entry.digest:
        raise TaskTreeUnavailable(
            f"{subject} file {path} does not match its content address"
        )
    try:
        content = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TaskFileUnsupported(f"{subject} file {path} is not UTF-8 text") from exc
    return TaskFile(
        path=path,
        content=content,
        digest=entry.digest,
        size_bytes=entry.size,
        mode=f"{entry.mode:04o}",
    )
