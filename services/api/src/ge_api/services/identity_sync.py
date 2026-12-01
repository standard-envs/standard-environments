"""One WorkOS identity sync pass, shared by the operator script and the worker's row."""

from __future__ import annotations

from typing import NamedTuple

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.identity_lifecycle import IdentityLifecycle, WorkOSEventFeed
from ge_api.services.workos_users import WorkOSUsers
from ge_core.adapters.oidc_identity import workos_provider
from ge_core.config import IdentitySettings


class IdentitySync(NamedTuple):
    """Counts for user deletions, session revocations and recovered profiles."""

    deleted: int
    revoked: int
    filled: int


async def sync_identities(
    sessions: async_sessionmaker[AsyncSession],
    identity: IdentitySettings,
    api_key: str,
) -> IdentitySync:
    """Drain WorkOS identity events before recovering missing profiles."""
    provider = workos_provider(identity)
    lifecycle = IdentityLifecycle(sessions, provider)
    feed = WorkOSEventFeed(api_key)
    deleted = await lifecycle.drain(feed.fetch)
    revoked = await lifecycle.drain_revocations(feed.fetch_revocations)
    repository = DatabasePrincipalRepository(
        sessions, workos_users=WorkOSUsers(api_key, provider)
    )
    return IdentitySync(deleted, revoked, await repository.recover_missing_profiles())
