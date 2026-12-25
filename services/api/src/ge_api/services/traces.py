"""Private uploaded trace folders, inherited read grants and retained CAS roots."""

from __future__ import annotations

import json
from functools import partial
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    RefinementJob,
    RefinementRound,
    TraceFolder,
    TraceFolderShare,
    TraceGroup,
    TraceLane,
    TraceRun,
    UploadSession,
    User,
    WorkflowDatabase,
)
from ge_api.services.api_keys import revoke_workflow_keys
from ge_api.services.data_removals import date_removals
from ge_api.services.deleted_analysis_trees import remember_deleted_cas_roots
from ge_api.services.gateway_cleanup import discard_secret
from ge_api.services.live_changes import notify_trace_folder
from ge_api.services.share_accounts import resolve_share_account
from ge_api.services.transcript_projection import run_read_in_projection_slot
from ge_api.services.trial_display import MAX_PLAYBACK_BYTES, playback_chunks
from ge_cli_core.scrubber import scrub
from ge_core.layer_manifest import LayerEntry
from ge_core.ports.identity import ADMIN_ROLES, Principal
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import CorruptObject, TooLarge, read_entry


class TraceNotFound(Exception):
    """A trace resource is absent or the caller may not access it."""


class TraceConflict(Exception):
    """A trace mutation conflicts with the stored records."""


class TraceDisplayTooLarge(Exception):
    """The ATIF exceeds the existing trial playback limits."""


def _own(principal: Principal) -> sa.ColumnElement[bool]:
    """The caller's folders. The one with other people's refinement sessions is theirs
    only while they are an admin (ADR-0099)."""
    owned = TraceFolder.owner_id == principal.user_id
    if principal.is_owner:
        return owned
    return sa.and_(owned, ~TraceFolder.keeps_refinement)


def _read_access(principal: Principal) -> sa.ColumnElement[bool]:
    """Operators can read their own folders but cannot use earlier shares; admins also
    read the one that keeps refinement's sessions, which has no shares."""
    if principal.is_owner:
        return sa.or_(_own(principal), TraceFolder.keeps_refinement)
    if principal.is_admin:
        return _own(principal)
    return sa.or_(
        _own(principal),
        sa.select(TraceFolderShare.folder_id)
        .where(
            TraceFolderShare.folder_id == TraceFolder.folder_id,
            TraceFolderShare.user_id == principal.user_id,
        )
        .exists(),
    )


async def list_trace_folders(
    session: AsyncSession, principal: Principal
) -> list[TraceFolder]:
    """List each folder the caller can read once."""
    return list(
        await session.scalars(
            sa.select(TraceFolder)
            .where(_read_access(principal))
            .order_by(TraceFolder.created_at.desc(), TraceFolder.folder_id)
        )
    )


async def readable_trace_folders(
    session: AsyncSession, principal: Principal, folder_ids: set[UUID]
) -> set[UUID]:
    """Return the requested folders visible to this subscriber."""
    return set(
        await session.scalars(
            sa.select(TraceFolder.folder_id).where(
                TraceFolder.folder_id.in_(folder_ids), _read_access(principal)
            )
        )
    )


async def readable_trace_runs(
    session: AsyncSession, principal: Principal, run_ids: set[UUID]
) -> set[UUID]:
    """The live runs among *run_ids* whose workflow folder the caller may read."""
    # Review, shown invalid: "return early for an admin, who can probe run ids here". An
    # admin reads their own workflows (`_read_access`), so that would end their live run
    # page, and a run they may not read is left out exactly as one that does not exist.
    rows = await session.execute(
        sa.select(TraceRun.run_id, TraceRun.workflow_id).where(
            TraceRun.run_id.in_(run_ids)
        )
    )
    workflows = {run_id: workflow_id for run_id, workflow_id in rows}
    readable = await readable_trace_folders(session, principal, set(workflows.values()))
    return {run for run, workflow in workflows.items() if workflow in readable}


async def readable_workflow_owners(
    session: AsyncSession, principal: Principal, workflow_id: UUID | None = None
) -> list[tuple[str, UUID]]:
    """The owner and id of each workflow the caller may read, or of the one named."""
    query = sa.select(TraceFolder.owner_id, TraceFolder.folder_id).where(
        _read_access(principal)
    )
    if workflow_id is not None:
        query = query.where(TraceFolder.folder_id == workflow_id)
    rows = await session.execute(query)
    return [(owner_id, folder_id) for owner_id, folder_id in rows]


async def list_trace_folder_shares(
    session: AsyncSession, principal: Principal, folder_id: UUID
) -> list[User]:
    """List a folder's sharees to its exact owner in email order."""
    owned = await session.scalar(
        sa.select(TraceFolder.folder_id).where(
            TraceFolder.folder_id == folder_id,
            TraceFolder.owner_id == principal.user_id,
        )
    )
    if owned is None:
        raise TraceNotFound
    return list(
        await session.scalars(
            sa.select(User)
            .join(TraceFolderShare, TraceFolderShare.user_id == User.user_id)
            .where(TraceFolderShare.folder_id == folder_id)
            .order_by(User.email, User.user_id)
        )
    )


async def read_trace_folder(
    session: AsyncSession, principal: Principal, folder_id: UUID
) -> tuple[TraceFolder, list[TraceGroup]]:
    """Authorize the folder before reading its uploaded groups."""
    folder = await session.scalar(
        sa.select(TraceFolder).where(
            TraceFolder.folder_id == folder_id, _read_access(principal)
        )
    )
    if folder is None:
        raise TraceNotFound
    groups = list(
        await session.scalars(
            sa.select(TraceGroup)
            .where(TraceGroup.folder_id == folder_id)
            .order_by(TraceGroup.uploaded_at.desc(), TraceGroup.group_id)
        )
    )
    return folder, groups


async def read_trace_group(
    session: AsyncSession, principal: Principal, group_id: UUID
) -> tuple[TraceGroup, list[TraceLane]]:
    """Authorize through the parent folder before reading the group's lanes."""
    group = await session.scalar(
        sa.select(TraceGroup)
        .join(TraceFolder, TraceFolder.folder_id == TraceGroup.folder_id)
        .where(TraceGroup.group_id == group_id, _read_access(principal))
    )
    if group is None:
        raise TraceNotFound
    lanes = list(
        await session.scalars(
            sa.select(TraceLane)
            .where(TraceLane.group_id == group_id)
            .order_by(TraceLane.depth, TraceLane.lane_id)
        )
    )
    return group, lanes


async def read_trace_lane_display(
    session: AsyncSession,
    principal: Principal,
    storage: ObjectStorage,
    lane_id: UUID,
) -> tuple[dict[str, Any], list[dict[str, Any]], int]:
    """Authorize the lane before a bounded, verified read of its masked ATIF."""
    lane = await session.scalar(
        sa.select(TraceLane)
        .join(TraceGroup, TraceGroup.group_id == TraceLane.group_id)
        .join(TraceFolder, TraceFolder.folder_id == TraceGroup.folder_id)
        .where(TraceLane.lane_id == lane_id, _read_access(principal))
    )
    if lane is None or lane.atif_digest is None:
        raise TraceNotFound
    try:
        return await run_read_in_projection_slot(
            partial(_read_trace_atif, storage, lane.atif_digest), _trace_playback
        )
    except TooLarge as exc:
        raise TraceDisplayTooLarge from exc
    except (FileNotFoundError, CorruptObject, ValueError) as exc:
        raise TraceNotFound from exc


async def _read_trace_atif(storage: ObjectStorage, digest: str) -> bytes:
    """Read one bounded, verified ATIF after acquiring projection admission."""
    size = await storage.stat(digest)
    return await read_entry(
        storage,
        LayerEntry(path="trajectory.json", digest=digest, size=size),
        # The trace display contract reuses the established trial reader budget.
        cap=MAX_PLAYBACK_BYTES,
    )


def _trace_playback(data: bytes) -> tuple[dict[str, Any], list[dict[str, Any]], int]:
    """Parse and mask verified trace bytes within the shared projection slot."""
    document = json.loads(data)
    if not isinstance(document, dict):
        raise TraceNotFound
    return playback_chunks(document, scrub)


async def _owned_folder(
    session: AsyncSession, principal: Principal, folder_id: UUID
) -> TraceFolder:
    """Lock the owning folder before changing any of its grants or descendants."""
    folder = await session.scalar(
        sa.select(TraceFolder)
        .where(TraceFolder.folder_id == folder_id, _own(principal))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if folder is None:
        raise TraceNotFound
    return folder


async def require_owned_folder(
    session: AsyncSession, principal: Principal, folder_id: UUID
) -> TraceFolder:
    """Lock and return *folder_id* only when owned by *principal*."""
    return await _owned_folder(session, principal, folder_id)


async def get_or_create_trace_folder(
    session: AsyncSession, principal: Principal, name: str
) -> TraceFolder:
    """Get or idempotently create the caller's own trace folder named *name*."""
    await session.execute(
        pg_insert(TraceFolder)
        .values(owner_id=principal.user_id, name=name)
        .on_conflict_do_nothing(index_elements=[TraceFolder.owner_id, TraceFolder.name])
    )
    folder = await session.scalar(
        sa.select(TraceFolder)
        .where(TraceFolder.owner_id == principal.user_id, TraceFolder.name == name)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if folder is None:
        raise TraceNotFound
    return folder


async def create_trace_folder(
    session: AsyncSession, principal: Principal, name: str
) -> TraceFolder:
    """Create a private folder owned by the authenticated account."""
    folder = TraceFolder(owner_id=principal.user_id, name=name)
    session.add(folder)
    await _flush_folder(session)
    await notify_trace_folder(session, folder.folder_id)
    return folder


async def rename_trace_folder(
    session: AsyncSession, principal: Principal, folder_id: UUID, name: str
) -> TraceFolder:
    """Rename a folder after locking and verifying its exact owner."""
    folder = await _owned_folder(session, principal, folder_id)
    folder.name = name
    await _flush_folder(session)
    await notify_trace_folder(session, folder_id)
    return folder


async def keep_refinement_sessions(
    session: AsyncSession, principal: Principal, folder_id: UUID, *, keeps: bool
) -> TraceFolder:
    """Mark an admin's own folder as the one that keeps the sessions of everybody's
    refinement jobs. Unmarked, it is an ordinary one again: it leaves what it has with
    its owner, who can then share it (ADR-0099)."""
    if not principal.is_owner:
        raise TraceNotFound
    folder = await _owned_folder(session, principal, folder_id)
    if keeps and not folder.keeps_refinement:
        if await list_trace_folder_shares(session, principal, folder_id):
            raise TraceConflict("stop sharing this workflow first")
        marked = await session.scalar(
            sa.select(TraceFolder.name).where(TraceFolder.keeps_refinement)
        )
        if marked is not None:
            raise TraceConflict(f"{marked!r} keeps refinement's sessions already")
    # Before the change too, so the admins who read it no longer get the notice.
    await notify_trace_folder(session, folder_id)
    folder.keeps_refinement = keeps
    await _flush_folder(session)
    await notify_trace_folder(session, folder_id)
    return folder


#: What to say when another workflow has a folder's place in one of these indexes.
_TAKEN = {
    "uq_trace_folders_owner_id_name": "you already have a workflow with that name",
    "uq_trace_folders_keeps_refinement": (
        "another workflow keeps refinement's sessions already"
    ),
}


async def _flush_folder(session: AsyncSession) -> None:
    """Translate only the database's own collisions of `_TAKEN` into a conflict."""
    try:
        await session.flush()
    except IntegrityError as exc:
        for index, why in _TAKEN.items():
            if index in str(exc):
                raise TraceConflict(why) from exc
        raise


async def _remember_group_roots(
    session: AsyncSession, groups: list[TraceGroup]
) -> None:
    """Lock lanes after their groups and retain every root the cascade removes."""
    if not groups:
        return
    lanes = list(
        await session.scalars(
            sa.select(TraceLane)
            .where(TraceLane.group_id.in_([group.group_id for group in groups]))
            .order_by(TraceLane.lane_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    roots = {
        group.upload_manifest_digest for group in groups if group.upload_manifest_digest
    }
    roots.update(
        digest
        for lane in lanes
        for digest in (lane.native_digest, lane.atif_digest)
        if digest
    )
    await remember_deleted_cas_roots(session, roots)


async def delete_trace_folder(
    session: AsyncSession, principal: Principal, folder_id: UUID
) -> None:
    """Close an owner's folder and date its removal, in the caller's transaction."""
    folder = await _owned_folder(session, principal, folder_id)
    await date_removals(
        session,
        [{"owner_id": folder.owner_id, "workflow_id": folder_id, "name": folder.name}],
    )
    await close_trace_folder(session, folder)


async def close_trace_folder(session: AsyncSession, folder: TraceFolder) -> None:
    """Take a locked folder from its owner and everyone it was shared with, and keep its
    traces for `remove_trace_folder`. All else is as if it was deleted (ADR-0096)."""
    folder_id = folder.folder_id
    # First, since the notice reads the owner and sharees from the rows changed below.
    # Review note: an open group page still hears it. `routers/live.py` admits `rest`
    # subjects once, at subscribe, and re-checks only owner and operator subjects on
    # events, so its `trace_folder:<id>` stays subscribed and its re-read answers 404.
    await notify_trace_folder(session, folder_id)
    await revoke_workflow_keys(session, folder_id)
    # Its database passwords go now, and with them the rows that name them.
    for ref in await session.scalars(
        sa.delete(WorkflowDatabase)
        .where(WorkflowDatabase.workflow_id == folder_id)
        .returning(WorkflowDatabase.secret_ref)
    ):
        discard_secret(session, ref)
    await session.execute(
        sa.delete(TraceFolderShare).where(TraceFolderShare.folder_id == folder_id)
    )
    runs = sa.select(TraceRun.run_id).where(TraceRun.workflow_id == folder_id)
    groups = sa.select(TraceGroup.group_id).where(TraceGroup.folder_id == folder_id)
    # What outlives a workflow names it no more, as after `remove_trace_folder`.
    for link, gone in (
        (RefinementRound.workflow_id, RefinementRound.workflow_id == folder_id),
        (RefinementJob.trace_run_id, RefinementJob.trace_run_id.in_(runs)),
        (UploadSession.folder_id, UploadSession.folder_id == folder_id),
        (UploadSession.trace_group_id, UploadSession.trace_group_id.in_(groups)),
    ):
        await session.execute(
            sa.update(link.class_)
            .where(gone)
            .values({link: None})
            .execution_options(synchronize_session=False)
        )
    await session.execute(
        sa.update(TraceFolder)
        .where(TraceFolder.folder_id == folder_id)
        .values(
            owner_id=None,
            former_owner_id=TraceFolder.owner_id,
            keeps_refinement=False,
        )
        .execution_options(synchronize_session=False)
    )


async def remove_trace_folder(session: AsyncSession, folder_id: UUID) -> None:
    """Retain a locked folder's roots and cascade it in the caller's transaction."""
    groups = list(
        await session.scalars(
            sa.select(TraceGroup)
            .where(TraceGroup.folder_id == folder_id)
            .order_by(TraceGroup.group_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    await _remember_group_roots(session, groups)
    # Its own readers were told when it was closed. The runs that refinement's workflow
    # keeps of it go now, and the admins still read that one.
    kept = [
        {"owner_id": owner_id, "kept_in": kept_in, "lanes": lanes}
        for kept_in, owner_id, lanes in await session.execute(
            sa.select(
                TraceFolder.folder_id,
                sa.func.coalesce(TraceFolder.owner_id, TraceFolder.former_owner_id),
                sa.func.array_agg(sa.distinct(TraceRun.lane)),
            )
            .join(TraceRun, TraceRun.workflow_id == TraceFolder.folder_id)
            .where(TraceRun.source_workflow_id == folder_id)
            .group_by(TraceFolder.folder_id)
        )
    ]
    for one in kept:
        await notify_trace_folder(session, one["kept_in"])
    # Only these runs say which lanes the refinement service may hold copies in.
    await date_removals(
        session,
        [{**one, "workflow_id": folder_id, "remove_at": sa.func.now()} for one in kept],
    )
    await session.execute(
        sa.delete(TraceFolder).where(TraceFolder.folder_id == folder_id)
    )


async def delete_trace_group(
    session: AsyncSession, principal: Principal, group_id: UUID
) -> None:
    """Lock folder, group and lanes before retaining roots and cascading a group."""
    folder_id = await session.scalar(
        sa.select(TraceGroup.folder_id)
        .join(TraceFolder, TraceFolder.folder_id == TraceGroup.folder_id)
        .where(
            TraceGroup.group_id == group_id,
            TraceFolder.owner_id == principal.user_id,
        )
    )
    if folder_id is None:
        raise TraceNotFound
    await _owned_folder(session, principal, folder_id)
    group = await session.scalar(
        sa.select(TraceGroup)
        .where(TraceGroup.group_id == group_id, TraceGroup.folder_id == folder_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if group is None:
        raise TraceNotFound
    await _remember_group_roots(session, [group])
    await notify_trace_folder(session, folder_id)
    await session.execute(sa.delete(TraceGroup).where(TraceGroup.group_id == group_id))
    await session.flush()


async def share_trace_folder(
    session: AsyncSession,
    principal: Principal,
    folder_id: UUID,
    user_id: str | None = None,
    *,
    email: str | None = None,
) -> None:
    """Idempotently grant a non-operator reader under folder and recipient locks."""
    folder = await _owned_folder(session, principal, folder_id)
    if folder.keeps_refinement:
        raise TraceConflict("a workflow that keeps refinement's sessions is not shared")
    # Review note: 409 for an operator's email, not 422, is ADR-0038's decision 4.
    refusal = "workflows cannot be shared with their owner or operators"
    if email is not None:
        recipient = await resolve_share_account(
            session,
            email,
            owner_id=principal.user_id,
            owner_label="workflow",
        )
        user_id = recipient.user_id
    # Review note: never both; the body, `TraceFolderShareWrite`, takes exactly one.
    if user_id is None:
        raise ValueError("share_trace_folder needs user_id or email")
    if user_id == principal.user_id:
        raise TraceConflict(refusal)
    role = await session.scalar(
        sa.select(User.role).where(User.user_id == user_id).with_for_update(read=True)
    )
    if role is None:
        return
    if role in ADMIN_ROLES:
        raise TraceConflict(refusal)
    try:
        await session.execute(
            pg_insert(TraceFolderShare)
            .values(folder_id=folder_id, user_id=user_id)
            .on_conflict_do_nothing(
                index_elements=[TraceFolderShare.folder_id, TraceFolderShare.user_id]
            )
        )
        await session.flush()
    except IntegrityError as exc:
        raise TraceConflict from exc
    await notify_trace_folder(session, folder_id)


async def unshare_trace_folder(
    session: AsyncSession, principal: Principal, folder_id: UUID, user_id: str
) -> None:
    """Withdraw a read grant while holding the owning folder lock."""
    await _owned_folder(session, principal, folder_id)
    # Before the delete, so the withdrawn reader's `trace_folders` gets the notice.
    await notify_trace_folder(session, folder_id)
    await session.execute(
        sa.delete(TraceFolderShare).where(
            TraceFolderShare.folder_id == folder_id, TraceFolderShare.user_id == user_id
        )
    )
    await session.flush()
