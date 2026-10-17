"""Store and read skill overlays: skill folders a run injects in place of the
task image's own, so edited prompts run before they are committed."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import SkillOverlay
from ge_api.services.bundle_stream import UploadRefused, store_streamed_bundle
from ge_api.services.upload_secrets import check_upload_secrets, member_scan
from ge_core.bundle import (
    MAX_SKILL_OVERLAY_BYTES,
    SKILL_FILE,
    is_skill_folder,
    skill_reference,
)
from ge_core.layer_manifest import LayerEntry
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage

MAX_OVERLAY_UNPACKED_BYTES = MAX_SKILL_OVERLAY_BYTES
MAX_OVERLAY_ENTRIES = 5_000
MAX_OVERLAY_FOLDERS = 64

__all__ = [
    "MAX_OVERLAY_UNPACKED_BYTES",
    "SkillOverlayNotFound",
    "launch_overlay_record",
    "list_skill_overlays",
    "load_skill_overlay",
    "overlay_record",
    "overlay_skills",
    "own_overlay_like",
    "store_skill_overlay",
]


class SkillOverlayNotFound(LookupError):
    """No overlay by that id that the caller may read."""


def _overlay_folders(entries: tuple[LayerEntry, ...]) -> list[str]:
    """The skill folder names of an uploaded tree; refuses anything else in it."""
    folders: list[str] = []
    for entry in entries:
        parts = entry.path.split("/")
        if "__pycache__" in parts or entry.path.endswith(".pyc"):
            raise UploadRefused(f"compiled Python is not a skill file: {entry.path}")
        if len(parts) > 1:
            continue
        if not entry.directory:
            raise UploadRefused(
                f"{entry.path} sits at the top level; upload skill folders only"
            )
        if not is_skill_folder(entry.path):
            raise UploadRefused(f"not a skill folder name: {entry.path!r}")
        folders.append(entry.path)
    if not folders:
        raise UploadRefused("the upload holds no skill folder")
    if len(folders) > MAX_OVERLAY_FOLDERS:
        raise UploadRefused(f"an overlay holds at most {MAX_OVERLAY_FOLDERS} folders")
    files = {entry.path for entry in entries if not entry.directory}
    missing = [name for name in folders if f"{name}/{SKILL_FILE}" not in files]
    if missing:
        raise UploadRefused(f"no {SKILL_FILE} in: {', '.join(missing)}")
    return sorted(folders)


async def store_skill_overlay(
    session: AsyncSession,
    storage: ObjectStorage,
    body: AsyncIterator[bytes],
    *,
    owner_id: str,
    label: str | None,
    key_prefix: str,
    allow: Sequence[str] = (),
    preserve_transaction: bool = False,
) -> SkillOverlay:
    """Stream a `.tar.gz` of skill folders into CAS, then record it for *owner_id*
    unless a file looks like a credential no *allow* glob covers."""
    # Refinement keeps its bounded stream inside the source/conversation fence.
    if not preserve_transaction:
        await session.rollback()
    # Refuses bad `allow` limits before a byte of the body is read.
    scan = member_scan(key_prefix, allow)
    streamed = await store_streamed_bundle(
        storage,
        body,
        max_unpacked=MAX_OVERLAY_UNPACKED_BYTES,
        max_entries=MAX_OVERLAY_ENTRIES,
        entry_file=None,
        member_scan=scan,
    )
    await check_upload_secrets(storage, streamed, allow=allow)
    row = SkillOverlay(
        owner_id=owner_id,
        manifest_digest=streamed.manifest.digest,
        folders=_overlay_folders(streamed.entries),
        file_count=sum(not entry.directory for entry in streamed.entries),
        unpacked_bytes=streamed.unpacked_bytes,
        label=label,
    )
    session.add(row)
    await session.flush()
    return row


async def load_skill_overlay(
    session: AsyncSession, principal: Principal, overlay_id: UUID
) -> SkillOverlay:
    """Admin overlay access excludes private refinement bundles."""
    query = sa.select(SkillOverlay).where(SkillOverlay.overlay_id == overlay_id)
    query = query.where(
        sa.or_(
            SkillOverlay.owner_id == principal.user_id,
            sa.and_(sa.literal(principal.is_admin), SkillOverlay.owner_only.is_(False)),
        )
    )
    row = await session.scalar(query)
    if row is None:
        raise SkillOverlayNotFound(f"no skill overlay {overlay_id}")
    return row


async def own_overlay_like(
    session: AsyncSession, principal: Principal, record: Mapping[str, Any]
) -> UUID | None:
    """The caller's overlay with *record*'s content: the recorded one when they may
    load it, else their newest upload of the same digest; None when they have none."""
    # Ordinary uploads retain admin access; refinement bundles require ownership.
    # An owned same-digest copy already grants the caller the exact same bytes.
    try:
        recorded = UUID(str(record.get("overlay_id")))
        return (await load_skill_overlay(session, principal, recorded)).overlay_id
    except (ValueError, SkillOverlayNotFound):
        pass
    return await session.scalar(
        sa.select(SkillOverlay.overlay_id)
        .where(
            SkillOverlay.owner_id == principal.user_id,
            SkillOverlay.manifest_digest == record.get("manifest_digest"),
        )
        .order_by(SkillOverlay.created_at.desc())
        .limit(1)
    )


async def list_skill_overlays(
    session: AsyncSession, principal: Principal, *, limit: int
) -> list[SkillOverlay]:
    """The caller's newest *limit* overlays."""
    rows = await session.scalars(
        sa.select(SkillOverlay)
        .where(SkillOverlay.owner_id == principal.user_id)
        .order_by(SkillOverlay.created_at.desc(), SkillOverlay.overlay_id.desc())
        .limit(limit)
    )
    return list(rows)


def overlay_record(row: SkillOverlay) -> dict[str, Any]:
    """What a job config records under `SKILL_OVERLAY_CONFIG_KEY`, frozen at launch."""
    return {
        **({"owner_only": True} if row.owner_only else {}),
        "overlay_id": str(row.overlay_id),
        "manifest_digest": row.manifest_digest,
        "folders": list(row.folders),
        "label": row.label,
    }


async def launch_overlay_record(
    session: AsyncSession, principal: Principal, overlay_id: UUID | None
) -> dict[str, Any] | None:
    """The record a launch freezes for *overlay_id*, loaded as the caller; None runs
    the image's own skills. Raises `SkillOverlayNotFound` for one they cannot read."""
    if overlay_id is None:
        return None
    return overlay_record(await load_skill_overlay(session, principal, overlay_id))


def overlay_skills(record: Mapping[str, Any]) -> list[str]:
    """The `agents[].skills` entries that inject every folder of *record*."""
    return [
        skill_reference(record["manifest_digest"], folder)
        for folder in record["folders"]
    ]
