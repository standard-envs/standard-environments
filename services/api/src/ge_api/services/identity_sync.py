"""One WorkOS identity sync pass, shared by the operator script and the worker's row."""

from __future__ import annotations

from typing import NamedTuple

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.identity_lifecycle import IdentityLifecycle, WorkOSDeletionFeed
from ge_api.services.workos_users import WorkOSUsers
from ge_core.adapters.oidc_identity import workos_provider
from ge_core.config import IdentitySettings


class IdentitySync(NamedTuple):
    """What one pass did: deletion events committed, account profiles filled."""

    deleted: int
    filled: int


async def sync_identities(
    sessions: async_sessionmaker[AsyncSession],
    identity: IdentitySettings,
    api_key: str,
) -> IdentitySync:
    """Drain every WorkOS deletion first, so a subject deleted now is never filled."""
    provider = workos_provider(identity)
    deleted = await IdentityLifecycle(sessions, provider).drain(
        WorkOSDeletionFeed(api_key).fetch
    )
    repository = DatabasePrincipalRepository(
        sessions, workos_users=WorkOSUsers(api_key, provider)
    )
    return IdentitySync(deleted, await repository.recover_missing_profiles())
