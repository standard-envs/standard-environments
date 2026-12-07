"""What People shows the owner: every account, and whether deletions still sync."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from enum import StrEnum

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.identity import (
    Identity,
    IdentityEventCursor,
    PeopleDirectoryState,
    PeopleInvitation,
    User,
)
from ge_api.schemas import DeletionSyncRead, PersonRead
from ge_api.services.invitation_expiry import (
    DIRECTORY_STATE_ID as DIRECTORY_STATE_ID,
)
from ge_api.services.invitation_expiry import notify_invitation_expiry
from ge_api.services.user_permissions import OWNER_AUDIENCE_KEY
from ge_api.services.workos_invitations import Invitation
from ge_core.adapters.oidc_identity import workos_provider
from ge_core.config import IdentitySettings

#: Missed reconcile runs before People calls the deletion sync stale.
STALE_AFTER_INTERVALS = 3

#: The `PersonRead` fields read straight off the `users` row.
_USER_FIELDS = tuple(name for name in PersonRead.model_fields if name != "has_identity")


class InvitationSnapshotOutcome(StrEnum):
    """Result of applying a pending-invitation snapshot to `people_invitations`."""

    SKIPPED = "skipped"
    STORED = "stored"
    EPOCH_MOVED = "epoch_moved"
    SUPERSEDED = "superseded"


async def list_people(
    session: AsyncSession, user_id: str | None = None
) -> list[PersonRead]:
    """Every account oldest first, or the one `user_id` names, as People shows it."""
    query = sa.select(
        User, sa.exists().where(Identity.user_id == User.user_id)
    ).order_by(User.created_at, User.user_id)
    if user_id is not None:
        query = query.where(User.user_id == user_id)
    rows = await session.execute(query)
    return [
        PersonRead.model_validate(
            {
                **{name: getattr(user, name) for name in _USER_FIELDS},
                "has_identity": has_identity,
            }
        )
        for user, has_identity in rows
    ]


async def deletion_sync(
    session: AsyncSession,
    identity: IdentitySettings,
    interval_seconds: int,
    now: datetime,
) -> DeletionSyncRead | None:
    if not identity.workos_client_id:
        return None
    cursor = await session.get(IdentityEventCursor, workos_provider(identity))
    checked_at = cursor.checked_at if cursor else None
    stale = checked_at is None or now - checked_at > timedelta(
        seconds=interval_seconds * STALE_AFTER_INTERVALS
    )
    return DeletionSyncRead(
        checked_at=checked_at, interval_seconds=interval_seconds, stale=stale
    )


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
    await session.execute(sa.delete(PeopleInvitation))
    rows = [_invitation_row(item) for item in pending if item.state == "pending"]
    session.add_all(rows)
    if rows:
        await notify_invitation_expiry(session)


async def invitation_epoch(session: AsyncSession) -> int:
    """The write count a fetch must still match when it stores its list."""
    state = await session.get(PeopleDirectoryState, DIRECTORY_STATE_ID)
    return 0 if state is None else state.invitation_epoch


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


async def _new_directory_state(
    session: AsyncSession, identity: IdentitySettings, interval_seconds: int
) -> PeopleDirectoryState:
    """A first invitation's row, with the sync facts the page already shows."""
    try:
        provider = workos_provider(identity)
    except ValueError:
        provider = None
    cursor = await session.get(IdentityEventCursor, provider) if provider else None
    return PeopleDirectoryState(
        state_id=DIRECTORY_STATE_ID,
        owner_key=OWNER_AUDIENCE_KEY,
        invitation_epoch=0,
        interval_seconds=interval_seconds,
        configured=provider is not None and bool(identity.workos_client_id),
        checked_at=cursor.checked_at if cursor is not None else None,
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


async def invitation_pending(session: AsyncSession, email: str) -> bool:
    """Whether a WorkOS invitation to that lowercased email is still open."""
    # Review finding (filter on `state`) does not hold: only pending rows are stored.
    pending = sa.exists().where(
        sa.func.lower(PeopleInvitation.email) == email,
        PeopleInvitation.expires_at > sa.func.now(),
    )
    return bool(await session.scalar(sa.select(pending)))


async def store_invitation(
    session: AsyncSession,
    item: Invitation,
    *,
    identity: IdentitySettings,
    interval_seconds: int,
) -> None:
    """Keep one invitation the owner just sent, resent or revoked."""
    state = await _directory_state(session)
    if state is None:
        state = await _insert_directory(
            session, await _new_directory_state(session, identity, interval_seconds)
        )
    await session.execute(
        sa.delete(PeopleInvitation).where(PeopleInvitation.invitation_id == item.id)
    )
    if item.state == "pending":
        session.add(_invitation_row(item))
        await notify_invitation_expiry(session)
    state.invitation_epoch += 1


async def store_pending_list(
    session: AsyncSession,
    identity: IdentitySettings,
    interval_seconds: int,
    pending: list[Invitation],
    replace_epoch: int | None = None,
) -> None:
    """Store WorkOS's pending list and mark that snapshot current."""
    try:
        provider = workos_provider(identity)
    except ValueError:
        provider = None
    await store_directory_state(
        session,
        provider=provider,
        configured=provider is not None and bool(identity.workos_client_id),
        interval_seconds=interval_seconds,
        pending=pending,
        replace_epoch=replace_epoch,
    )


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
