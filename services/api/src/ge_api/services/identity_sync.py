"""One WorkOS identity sync pass, shared by the operator script and the worker's row."""

from __future__ import annotations

import logging
from typing import NamedTuple

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.identity_lifecycle import IdentityLifecycle, WorkOSEventFeed
from ge_api.services.people import (
    InvitationSnapshotOutcome,
    begin_invitation_snapshot,
    store_directory_state,
)
from ge_api.services.workos_http import WorkOSUnavailable
from ge_api.services.workos_invitations import (
    InvitationRefused,
    InvitationsUnavailable,
    WorkOSInvitations,
)
from ge_api.services.workos_users import WorkOSUsers
from ge_api.settings import ApiSettings
from ge_core.adapters.oidc_identity import workos_provider
from ge_core.config import IdentitySettings

#: `ApiSettings.identity_sync_interval_seconds`, used when a caller does not pass one.
_SYNC_INTERVAL = ApiSettings.model_fields["identity_sync_interval_seconds"].default

logger = logging.getLogger(__name__)


class InvitationSnapshotStale(RuntimeError):
    """An invitation mutation committed during fetch, so the snapshot was dropped."""


class IdentitySync(NamedTuple):
    """Counts for user deletions, session revocations and recovered profiles."""

    deleted: int
    revoked: int
    filled: int


async def reconcile_deletions(
    sessions: async_sessionmaker[AsyncSession],
    identity: IdentitySettings,
    api_key: str,
    *,
    interval_seconds: int | None = None,
) -> int:
    """Drain `user.deleted` events and copy the deletion cursor to People."""
    provider = workos_provider(identity)
    lifecycle = IdentityLifecycle(sessions, provider)
    feed = WorkOSEventFeed(api_key)
    deleted = await lifecycle.drain(feed.fetch)
    async with sessions() as session, session.begin():
        await store_directory_state(
            session,
            provider=provider,
            configured=bool(identity.workos_client_id),
            interval_seconds=interval_seconds or _SYNC_INTERVAL,
            pending=None,
        )
    return deleted


async def reconcile_revocations(
    sessions: async_sessionmaker[AsyncSession],
    identity: IdentitySettings,
    api_key: str,
) -> int:
    """Drain `session.revoked` events from the WorkOS Events API."""
    provider = workos_provider(identity)
    lifecycle = IdentityLifecycle(sessions, provider)
    feed = WorkOSEventFeed(api_key)
    return await lifecycle.drain_revocations(feed.fetch_revocations)


async def sync_identities(
    sessions: async_sessionmaker[AsyncSession],
    identity: IdentitySettings,
    api_key: str,
    *,
    invitations: WorkOSInvitations | None = None,
    interval_seconds: int | None = None,
) -> IdentitySync:
    """Drain WorkOS identity events, then store the owner's People snapshot."""
    provider = workos_provider(identity)
    lifecycle = IdentityLifecycle(sessions, provider)
    feed = WorkOSEventFeed(api_key)
    deleted = await lifecycle.drain(feed.fetch)
    revoked = await lifecycle.drain_revocations(feed.fetch_revocations)
    repository = DatabasePrincipalRepository(
        sessions, workos_users=WorkOSUsers(api_key, provider)
    )
    profile_error: WorkOSUnavailable | None = None
    filled = 0
    try:
        filled = await repository.recover_missing_profiles()
    except WorkOSUnavailable as exc:
        logger.warning(
            "identity sync failed to recover profiles after %s",
            type(exc).__name__,
        )
        profile_error = exc
    pending = None
    captured = None
    token = None
    invitation_error: InvitationsUnavailable | InvitationRefused | None = None
    if invitations is not None:
        async with sessions() as session, session.begin():
            captured, token = await begin_invitation_snapshot(session)
        try:
            pending = await invitations.pending()
        except (InvitationsUnavailable, InvitationRefused) as exc:
            logger.warning(
                "identity sync left the stored invitation list after %s",
                type(exc).__name__,
            )
            invitation_error = exc
            pending = None
            captured = None
            token = None
    async with sessions() as session, session.begin():
        outcome = await store_directory_state(
            session,
            provider=provider,
            configured=bool(identity.workos_client_id),
            interval_seconds=interval_seconds or _SYNC_INTERVAL,
            pending=pending,
            replace_epoch=captured,
            snapshot_token=token,
        )
    if profile_error is not None:
        raise profile_error
    if invitation_error is not None:
        raise invitation_error
    if outcome is InvitationSnapshotOutcome.EPOCH_MOVED:
        raise InvitationSnapshotStale(
            "invitation snapshot dropped because an invitation write committed"
        )
    return IdentitySync(deleted, revoked, filled)
