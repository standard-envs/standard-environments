"""The file tree of one published task, read from its layer manifest.

**Nothing is materialised.** A task's contents are fully described by the layer
manifest `tasks.archive_digest` addresses -- paths, sizes, modes, and per-file
digests -- so browsing a 480-task corpus costs one small object read per task
rather than one bundle extraction. That is the whole reason this exists beside
`task_workspace.read_task_workspace`, which *does* materialise: the workspace
needs file *contents* (`instruction.md`, `task.toml`, the criteria sources) and
the tree needs only what the manifest already says.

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
from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task
from ge_api.services.authoring import MAX_MANIFEST_BYTES, MAX_TREE_ENTRIES
from ge_api.services.visibility import visible_to
from ge_core.layer_manifest import (
    LayerEntry,
    LayerManifestError,
    decode_layer_manifest,
    digest_bytes,
)
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage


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


def _project(entries: tuple[LayerEntry, ...]) -> tuple[TaskTreeEntry, ...]:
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


def _decode(raw: bytes, archive_digest: str) -> tuple[TaskTreeEntry, ...]:
    """Validate and project, off the event loop.

    The address check is not ceremony: `archive_digest` *is* the hash of these
    bytes, so a mismatch means the store returned something other than what the
    index names -- which is a corrupt read, not a manifest to be parsed.
    """
    if len(raw) > MAX_MANIFEST_BYTES:
        raise TaskTreeUnavailable("task manifest exceeds 16 MiB")
    if digest_bytes(raw) != archive_digest:
        raise TaskTreeUnavailable("task manifest does not match its content address")
    try:
        entries = decode_layer_manifest(raw)
    except LayerManifestError as exc:
        # The tarball case lands here: `put_dir` stored gzip under this digest
        # and the JSON parse is how that announces itself.
        raise TaskTreeUnavailable(
            "task bundle is not stored as a layer manifest, so it has no "
            f"browsable tree ({exc})"
        ) from exc
    if len(entries) > MAX_TREE_ENTRIES:
        raise TaskTreeUnavailable("task tree has too many entries")
    return _project(entries)


async def read_task_tree(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    task_id: UUID,
) -> tuple[TaskTreeEntry, ...]:
    """Every manifest entry for one visible task, sorted by path.

    Sorted here rather than at the route, so paging is over a stable order: an
    offset into an unordered sequence drops and repeats rows exactly the way an
    unordered SQL page does.
    """
    task = await session.scalar(
        sa.select(Task).where(Task.task_id == task_id, visible_to(principal))
    )
    if task is None:
        raise TaskTreeNotFound(f"no task {task_id}")
    if task.archive_digest is None:
        raise TaskTreeUnavailable("task bundle is indexed but absent from storage")
    get_bytes = getattr(storage, "get_bytes", None)
    if not callable(get_bytes):
        raise TaskTreeUnavailable(
            "reading a task tree requires object storage that can serve raw bytes"
        )
    try:
        raw = await get_bytes(task.archive_digest)
    except (FileNotFoundError, OSError) as exc:
        raise TaskTreeUnavailable("task bundle is unavailable") from exc
    return await asyncio.to_thread(_decode, raw, task.archive_digest)
