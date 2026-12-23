"""The stored People directory row and pending invitations the WorkOS sync writes."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.identity import (
    IdentityEventCursor,
    PeopleDirectoryState,
    PeopleInvitation,
)
from ge_api.services.user_permissions import OWNER_AUDIENCE_KEY
from ge_api.services.workos_invitations import Invitation

#: The one `people_directory_state` row the owner's replica reads.
DIRECTORY_STATE_ID = "directory"


class InvitationSnapshotOutcome(StrEnum):
    """Result of applying a pending-invitation snapshot to `people_invitations`."""

    SKIPPED = "skipped"
    STORED = "stored"
    EPOCH_MOVED = "epoch_moved"
    SUPERSEDED = "superseded"


def _invitation_row(item: Invitation) -> PeopleInvitation:
    """One stored invitation. The accept link stays with WorkOS."""
    return PeopleInvitation(
        invitation_id=item.id,
        email=item.email,
        state=item.state,
        expires_at=item.expires_at,
        created_at=item.created_at,
        owner_key=OWNER_AUDIENCE_KEY,
    )


async def replace_pending_invitations(
    session: AsyncSession, pending: list[Invitation]
) -> None:
    """Replace the stored pending list with the one WorkOS just returned."""
    # Review finding: this wakes no expiry loop, and need not. None runs here, and a
    # build that registers one brings its own webhook and sync, which wake it.
    await session.execute(sa.delete(PeopleInvitation))
    session.add_all(
        _invitation_row(item) for item in pending if item.state == "pending"
    )


async def begin_invitation_snapshot(session: AsyncSession) -> tuple[int, int]:
    """Issue the next snapshot token and return it with the invitation epoch.

    The identity sync commits this before it calls WorkOS.
    """
    state = await _directory_state(session)
    if state is None:
        state = await _insert_directory(
            session,
            PeopleDirectoryState(
                state_id=DIRECTORY_STATE_ID,
                owner_key=OWNER_AUDIENCE_KEY,
                invitation_epoch=0,
                snapshot_issued=0,
                snapshot_stored=0,
                interval_seconds=0,
                configured=False,
            ),
        )
    state.snapshot_issued = int(state.snapshot_issued or 0) + 1
    return state.invitation_epoch, state.snapshot_issued


async def _directory_state(session: AsyncSession) -> PeopleDirectoryState | None:
    """The directory row as committed, locked until this transaction ends."""
    return await session.get(
        PeopleDirectoryState,
        DIRECTORY_STATE_ID,
        populate_existing=True,
        with_for_update=True,
    )


async def _insert_directory(
    session: AsyncSession, state: PeopleDirectoryState
) -> PeopleDirectoryState:
    """Insert the directory row if it is missing, then lock the committed row."""
    await session.execute(
        pg_insert(PeopleDirectoryState)
        .values(
            state_id=state.state_id,
            checked_at=state.checked_at,
            interval_seconds=state.interval_seconds,
            configured=state.configured,
            invitations_at=state.invitations_at,
            invitation_epoch=state.invitation_epoch,
            snapshot_issued=state.snapshot_issued or 0,
            snapshot_stored=state.snapshot_stored or 0,
            owner_key=state.owner_key,
        )
        .on_conflict_do_nothing(index_elements=["state_id"])
    )
    locked = await _directory_state(session)
    if locked is None:
        raise RuntimeError("people directory row missing after insert")
    return locked


async def store_directory_state(
    session: AsyncSession,
    *,
    provider: str | None,
    configured: bool,
    interval_seconds: int,
    pending: list[Invitation] | None,
    replace_epoch: int | None = None,
    snapshot_token: int | None = None,
) -> InvitationSnapshotOutcome:
    """Write the deletion-sync row, and the pending list when WorkOS answered."""
    state = await _directory_state(session)
    # The cursor is read after the directory lock, so a commit we waited on is visible.
    cursor = await session.get(IdentityEventCursor, provider) if provider else None
    incoming = cursor.checked_at if cursor is not None else None
    if state is None:
        state = await _insert_directory(
            session,
            PeopleDirectoryState(
                state_id=DIRECTORY_STATE_ID,
                owner_key=OWNER_AUDIENCE_KEY,
                invitation_epoch=0,
                snapshot_issued=0,
                snapshot_stored=0,
                interval_seconds=interval_seconds,
                configured=configured,
                checked_at=incoming,
            ),
        )
    if not (
        incoming is not None
        and state.checked_at is not None
        and incoming < state.checked_at
    ):
        state.checked_at = incoming
    state.interval_seconds = interval_seconds
    state.configured = configured
    state.owner_key = OWNER_AUDIENCE_KEY
    if pending is None:
        return InvitationSnapshotOutcome.SKIPPED
    # A send or revoke that committed during the fetch keeps its row.
    if replace_epoch is not None and state.invitation_epoch != replace_epoch:
        return InvitationSnapshotOutcome.EPOCH_MOVED
    # A fetch that started earlier does not put its list back over a later one.
    # Review finding (page reads should take a snapshot token too), left as is:
    # the approved condition is that only a sync that calls WorkOS issues one.
    # An unversioned read does not replace a list that already has a token.
    stored = int(state.snapshot_stored or 0)
    if snapshot_token is None:
        if stored:
            return InvitationSnapshotOutcome.SUPERSEDED
    elif snapshot_token < stored:
        return InvitationSnapshotOutcome.SUPERSEDED
    await replace_pending_invitations(session, pending)
    if snapshot_token is not None:
        state.snapshot_stored = snapshot_token
    state.invitations_at = datetime.now(UTC)
    return InvitationSnapshotOutcome.STORED
