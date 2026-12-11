"""Pointer authorization and manifest expansion for repository imports."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import aclosing

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.base import text_array
from ge_api.db.tables import DraftRevision, Task, TaskDraft, User
from ge_api.services.visibility import visible_to
from ge_cli_core.repo_manifest import MAX_MANIFEST_BYTES
from ge_core.bundle import MAX_BUNDLE_ENTRIES
from ge_core.github_app import GithubApp, TreeEntry
from ge_core.layer_manifest import decode_layer_manifest, read_layer_manifest
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage, StoredObject
from ge_core.repo_tasks import (
    POINTER_SUFFIX,
    StorePointer,
    parse_pointer,
    pointed_files,
)
from ge_core.storage_stream import run_blocking


def allowed_pointer_manifests_query(
    owner_id: str, owner_role: Role, digests: AbstractSet[str]
) -> sa.CompoundSelect[tuple[str | None]]:
    """Query manifests on tasks readable by *owner_id*, drafts, or fork parents."""
    wanted = sa.any_(text_array(sorted(digests)))
    principal = Principal(user_id=owner_id, role=owner_role)
    fork_task = aliased(Task)
    visible_tasks = sa.select(Task.archive_digest).where(
        Task.archive_digest == wanted,
        visible_to(principal),
    )
    own_drafts = (
        sa.select(DraftRevision.manifest_digest)
        .join(TaskDraft, TaskDraft.draft_id == DraftRevision.draft_id)
        .where(
            TaskDraft.contributor_id == owner_id,
            DraftRevision.manifest_digest == wanted,
        )
    )
    # Review note (STA-79): `tasks.digest` has a global UNIQUE constraint (`tasks.py`),
    # so joining on `forked_from_digest == Task.digest` identifies the exact parent row.
    fork_parents = (
        sa.select(Task.archive_digest)
        .join(fork_task, fork_task.forked_from_digest == Task.digest)
        .where(
            fork_task.contributor_id == owner_id,
            fork_task.forked_from_digest.is_not(None),
            Task.archive_digest == wanted,
        )
    )
    draft_fork_parents = (
        sa.select(Task.archive_digest)
        .join(TaskDraft, TaskDraft.forked_from_digest == Task.digest)
        .where(
            TaskDraft.contributor_id == owner_id,
            TaskDraft.forked_from_digest.is_not(None),
            Task.archive_digest == wanted,
        )
    )
    return sa.union(visible_tasks, own_drafts, fork_parents, draft_fork_parents)


async def allowed_pointer_manifests(
    session: AsyncSession,
    owner_id: str,
    digests: AbstractSet[str],
) -> set[str]:
    """Return which *digests* *owner_id*'s repository import may name in a pointer."""
    if not digests:
        return set()
    owner_role = (
        await session.scalar(sa.select(User.role).where(User.user_id == owner_id))
        or Role.CONTRIBUTOR
    )
    # Non-admin sources resolve only readable task, own draft, or fork-parent manifests.
    if Principal(user_id=owner_id, role=owner_role).is_admin:
        return set(digests)
    rows = await session.scalars(
        allowed_pointer_manifests_query(owner_id, owner_role, digests)
    )
    return {digest for digest in rows if digest is not None}


async def _kept_pointer_bytes(storage: ObjectStorage, stored: StoredObject) -> bytes:
    """Read a kept pointer's bytes from *storage*."""
    # Review note (PR 1288): a prefix read, unverified; only an altered store object
    # could differ from its digest, and every run's read checks each digest.
    if stored.size_bytes == 0:
        return b""
    return await storage.get_prefix(stored.digest, stored.size_bytes)


async def _remote_pointer_bytes(
    github: GithubApp,
    token: str,
    full_name: str,
    entry: TreeEntry,
    reads: asyncio.Semaphore | None,
) -> bytes:
    """Stream an unkept pointer's bytes from GitHub without storing them in CAS."""
    raw = bytearray()
    async with (
        reads or contextlib.nullcontext(),
        aclosing(github.blob(token, full_name, entry.sha)) as chunks,
    ):
        async for chunk in chunks:
            raw += chunk
            if len(raw) > MAX_MANIFEST_BYTES:
                raise ValueError(f"{entry.path} is over {MAX_MANIFEST_BYTES} bytes")
    return bytes(raw)


async def parse_kept_pointers(
    storage: ObjectStorage,
    pointers: Sequence[TreeEntry],
    kept: Mapping[str, StoredObject],
) -> list[tuple[TreeEntry, StorePointer]]:
    """Read and parse kept `*.cas.toml` entries from *storage*."""
    return [
        (
            entry,
            parse_pointer(
                entry.path, await _kept_pointer_bytes(storage, kept[entry.sha])
            ),
        )
        for entry in pointers
    ]


async def parse_folder_pointers(
    storage: ObjectStorage,
    github: GithubApp,
    token: str,
    full_name: str,
    files: Sequence[TreeEntry],
    kept: Mapping[str, StoredObject],
    *,
    reads: asyncio.Semaphore | None = None,
) -> list[tuple[TreeEntry, StorePointer]]:
    """Read and parse a folder's `*.cas.toml` entries without storing unkept blobs."""
    parsed: list[tuple[TreeEntry, StorePointer]] = []
    for entry in files:
        if not entry.path.endswith(POINTER_SUFFIX):
            continue
        stored = kept.get(entry.sha)
        raw = (
            await _kept_pointer_bytes(storage, stored)
            if stored is not None
            else await _remote_pointer_bytes(github, token, full_name, entry, reads)
        )
        parsed.append((entry, parse_pointer(entry.path, raw)))
    return parsed


async def expand_pointers(
    storage: ObjectStorage,
    committed: AbstractSet[str],
    parsed: Sequence[tuple[TreeEntry, StorePointer]],
    allowed: AbstractSet[str],
) -> dict[str, TreeEntry]:
    """Expand authorized *parsed* pointers from *storage*, refusing unowned or missing
    manifests identically and failing on duplicate paths or entry-cap overflow."""
    found: dict[str, TreeEntry] = {}
    for entry, pointer in parsed:
        if pointer.manifest not in allowed:
            raise ValueError(
                f"{entry.path}: {pointer.manifest} is not in the content store"
            )
        try:
            manifest = await read_layer_manifest(storage, pointer.manifest)
        except FileNotFoundError as exc:
            raise ValueError(
                f"{entry.path}: {pointer.manifest} is not in the content store"
            ) from exc
        # On the blocking pool: a 100,000-entry manifest takes about a second of CPU.
        decoded = await run_blocking(decode_layer_manifest, manifest)
        for named in pointed_files(entry.path, pointer, decoded):
            if named.path in committed or named.path in found:
                raise ValueError(
                    f"{named.path} is both committed and named by a pointer"
                )
            found[named.path] = named
            # The bundle's own entry cap, met here so no later manifest is read.
            if len(committed) + len(found) > MAX_BUNDLE_ENTRIES:
                raise ValueError(f"bundle has more than {MAX_BUNDLE_ENTRIES} entries")
    return found
