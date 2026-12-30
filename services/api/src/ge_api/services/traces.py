"""Private uploaded trace folders, inherited read grants and retained CAS roots."""

from __future__ import annotations

import json
from collections.abc import Collection
from functools import partial
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    RefinementCredentialChoice,
    RefinementJob,
    RefinementRound,
    TraceFolder,
    TraceFolderShare,
    TraceGroup,
    TraceLane,
    TraceRun,
    TraceSession,
    UploadSession,
    User,
    WorkflowDatabase,
    WorkflowLaneRepository,
    WorkflowStagedSetting,
)
from ge_api.db.tables.gateway_routes import GatewayCallWork
from ge_api.services.api_keys import revoke_workflow_keys
from ge_api.services.data_removals import date_lane_removal, date_removals
from ge_api.services.deleted_analysis_trees import remember_deleted_cas_roots
from ge_api.services.gateway_cleanup import discard_secret
from ge_api.services.live_changes import (
    notify_refinement,
    notify_trace_folder,
    notify_trace_run,
)
from ge_api.services.share_accounts import resolve_share_account
from ge_api.services.transcript_projection import run_read_in_projection_slot
from ge_api.services.trial_display import MAX_PLAYBACK_BYTES, playback_chunks
from ge_cli_core.scrubber import scrub
from ge_cli_core.workflow_names import clean_lane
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


class TraceServiceUnavailable(Exception):
    """Refinement service could not be reached to confirm a zero-run lane."""


def _listed(principal: Principal) -> sa.ColumnElement[bool]:
    """The caller's own workflows and those shared with them. Operators see only their
    own and cannot use earlier shares."""
    owned = TraceFolder.owner_id == principal.user_id
    if principal.is_admin:
        return owned
    return sa.or_(
        owned,
        sa.select(TraceFolderShare.folder_id)
        .where(
            TraceFolderShare.folder_id == TraceFolder.folder_id,
            TraceFolderShare.user_id == principal.user_id,
        )
        .exists(),
    )


def _opened(principal: Principal) -> sa.ColumnElement[bool]:
    """What the caller can open by its id. For an admin that is one more, which is
    nobody's workflow: the collected refinement sessions (ADR-0099)."""
    if principal.is_owner:
        return sa.or_(_listed(principal), TraceFolder.keeps_refinement)
    return _listed(principal)


async def list_trace_folders(
    session: AsyncSession, principal: Principal
) -> list[TraceFolder]:
    """List each workflow of the caller's, or shared with them, once."""
    return list(
        await session.scalars(
            sa.select(TraceFolder)
            .where(_listed(principal))
            .order_by(TraceFolder.created_at.desc(), TraceFolder.folder_id)
        )
    )


async def readable_trace_folders(
    session: AsyncSession,
    principal: Principal,
    folder_ids: Collection[UUID],
    *,
    listed_only: bool = False,
) -> set[UUID]:
    """Return the requested folders this subscriber can open or, if asked, list."""
    visible = _listed(principal) if listed_only else _opened(principal)
    return set(
        await session.scalars(
            sa.select(TraceFolder.folder_id).where(
                TraceFolder.folder_id.in_(folder_ids), visible
            )
        )
    )


async def readable_trace_runs(
    session: AsyncSession, principal: Principal, run_ids: set[UUID]
) -> set[UUID]:
    """The live runs among *run_ids* whose workflow folder the caller may read."""
    # Review, shown invalid: "return early for an admin, who can probe run ids here". An
    # admin reads their own workflows (`_opened`), so that would end their live run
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
    """The owner and id of each workflow `list_trace_folders` has, or of one of them."""
    query = sa.select(TraceFolder.owner_id, TraceFolder.folder_id).where(
        _listed(principal)
    )
    if workflow_id is not None:
        query = query.where(TraceFolder.folder_id == workflow_id)
    rows = await session.execute(query)
    return [(owner_id, folder_id) for owner_id, folder_id in rows]


async def opens_workflow(
    session: AsyncSession, principal: Principal, workflow_id: UUID
) -> bool | None:
    """Whether the workflow is the caller's own; None when they may not open it."""
    owned: bool | None = await session.scalar(
        sa.select(TraceFolder.owner_id.is_not_distinct_from(principal.user_id)).where(
            TraceFolder.folder_id == workflow_id, _opened(principal)
        )
    )
    return owned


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
            TraceFolder.folder_id == folder_id, _listed(principal)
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
        .where(TraceGroup.group_id == group_id, _listed(principal))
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
        .where(TraceLane.lane_id == lane_id, _listed(principal))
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
        .where(
            TraceFolder.folder_id == folder_id,
            TraceFolder.owner_id == principal.user_id,
        )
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
    await _flush_folder_name(session)
    await notify_trace_folder(session, folder.folder_id)
    return folder


async def rename_trace_folder(
    session: AsyncSession, principal: Principal, folder_id: UUID, name: str
) -> TraceFolder:
    """Rename a folder after locking and verifying its exact owner."""
    folder = await _owned_folder(session, principal, folder_id)
    folder.name = name
    await _flush_folder_name(session)
    await notify_trace_folder(session, folder_id)
    return folder


async def _flush_folder_name(session: AsyncSession) -> None:
    """Translate only the database's owner/name collision into a named conflict."""
    try:
        await session.flush()
    except IntegrityError as exc:
        if "uq_trace_folders_owner_id_name" in str(exc):
            raise TraceConflict("you already have a workflow with that name") from exc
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


async def delete_workflow_lane(
    session: AsyncSession,
    principal: Principal,
    workflow_id: UUID,
    lane: str,
    *,
    refinement_configured: bool,
    service_has_lane: bool | None = True,
    affected_rounds: Collection[str] = (),
) -> None:
    """Delete one lane's runs, config, and service state in the caller's transaction."""
    cleaned = clean_lane(lane)
    # FOR NO KEY UPDATE serializes folder deletes and FOR SHARE run creation while
    # staying compatible with end_run's FK FOR KEY SHARE.
    folder = await session.scalar(
        sa.select(TraceFolder)
        .where(
            TraceFolder.folder_id == workflow_id,
            TraceFolder.owner_id == principal.user_id,
        )
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if folder is None:
        raise TraceNotFound
    owner_id = folder.owner_id
    files_owner = folder.files_owner
    assert owner_id is not None and files_owner is not None
    runs = list(
        await session.scalars(
            sa.select(TraceRun)
            .where(TraceRun.workflow_id == workflow_id, TraceRun.lane == cleaned)
            .order_by(TraceRun.run_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    sessions_by_run: dict[UUID, list[UUID]] = {}
    if runs:
        run_ids = [run.run_id for run in runs]
        for run_id, session_id in await session.execute(
            sa.select(TraceSession.run_id, TraceSession.session_id).where(
                TraceSession.run_id.in_(run_ids)
            )
        ):
            sessions_by_run.setdefault(run_id, []).append(session_id)
        await session.execute(sa.delete(TraceRun).where(TraceRun.run_id.in_(run_ids)))
        session.add_all(
            [
                GatewayCallWork(
                    kind="workflow",
                    subject=json.dumps(
                        [files_owner, str(workflow_id), cleaned, run.folder],
                        ensure_ascii=False,
                    ),
                )
                for run in runs
            ]
        )
    deleted_repos = list(
        await session.scalars(
            sa.delete(WorkflowLaneRepository)
            .where(
                WorkflowLaneRepository.workflow_id == workflow_id,
                WorkflowLaneRepository.lane == cleaned,
            )
            .returning(WorkflowLaneRepository.lane)
        )
    )
    deleted_db_refs = list(
        await session.scalars(
            sa.delete(WorkflowDatabase)
            .where(
                WorkflowDatabase.workflow_id == workflow_id,
                WorkflowDatabase.lane == cleaned,
            )
            .returning(WorkflowDatabase.secret_ref)
        )
    )
    for ref in deleted_db_refs:
        discard_secret(session, ref)
    deleted_creds = list(
        await session.scalars(
            sa.delete(RefinementCredentialChoice)
            .where(
                RefinementCredentialChoice.workflow_id == workflow_id,
                RefinementCredentialChoice.lane == cleaned,
                RefinementCredentialChoice.eval_id.is_(None),
            )
            .returning(RefinementCredentialChoice.choice_id)
        )
    )
    deleted_staged = list(
        await session.scalars(
            sa.delete(WorkflowStagedSetting)
            .where(
                WorkflowStagedSetting.workflow_id == workflow_id,
                WorkflowStagedSetting.lane == cleaned,
            )
            .returning(WorkflowStagedSetting.name)
        )
    )
    nulled_rounds = list(
        await session.scalars(
            sa.update(RefinementRound)
            .where(
                RefinementRound.workflow_id == workflow_id,
                RefinementRound.lane == cleaned,
            )
            .values(workflow_id=None)
            .returning(RefinementRound.round_id)
            .execution_options(synchronize_session=False)
        )
    )
    had_app_rows = bool(
        runs
        or deleted_repos
        or deleted_db_refs
        or deleted_creds
        or deleted_staged
        or nulled_rounds
    )
    if refinement_configured:
        if not had_app_rows and service_has_lane is None:
            raise TraceServiceUnavailable
        if had_app_rows or service_has_lane:
            # Review, shown invalid: per-owner lane-removal and worker concurrency caps
            # are omitted without a measured incident (CLAUDE.md Code rules 12 & 14;
            # see ge_worker/data_removals.py _waiting).
            await date_lane_removal(session, owner_id, workflow_id, cleaned)
            await notify_refinement(
                session, workflow_id, rounds=affected_rounds, evals_of=owner_id
            )
    for run in runs:
        await notify_trace_run(
            session, run.run_id, session_ids=sessions_by_run.get(run.run_id, ())
        )
    await notify_trace_folder(session, workflow_id)


async def close_trace_folder(session: AsyncSession, folder: TraceFolder) -> None:
    """Take a locked folder from its owner and everyone it was shared with, and keep its
    traces for `remove_trace_folder`. All else is as if it was deleted (ADR-0096)."""
    folder_id = folder.folder_id
    # First, since the notice reads the owner and sharees from the rows changed below.
    # Review note: an open group page still hears it. `routers/live.py` admits `rest`
    # subjects once, at subscribe, and re-checks only owner and operator subjects on
    # events, so its `trace_folder:<id>` stays subscribed and its re-read answers 404.
    await notify_trace_folder(session, folder_id)
    await notify_refinement(session, evals_of=folder.owner_id)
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
        .values(owner_id=None, former_owner_id=TraceFolder.owner_id)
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
    # Its own readers were told when it was closed. The runs collected of it go now, and
    # an admin may have that page open. Review (PR 4783), shown invalid: their files do
    # not stay, `kept_session_run_deletion_ask` asks for each deleted run's folder.
    for kept_in in await session.scalars(
        sa.select(TraceRun.workflow_id)
        .where(TraceRun.source_workflow_id == folder_id)
        .distinct()
    ):
        await notify_trace_folder(session, kept_in)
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
    await _owned_folder(session, principal, folder_id)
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
