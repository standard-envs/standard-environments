"""One click reads allowance for the caller's own live credentials."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.credentials import UserCredential
from ge_api.services.credentials import (
    CredentialUnusable,
    list_credentials,
    refresh_due,
    refresh_subscription_credential_if_due,
)
from ge_core.credentials.oauth_refresh import (
    OAuthRefreshRefused,
    OAuthRefreshUnavailable,
)
from ge_core.credentials.usage import (
    USAGE_READERS,
    UsageRead,
    UsageStatus,
    read_usage,
    unsupported_usage,
)
from ge_core.ports.secrets import SecretNotFound, SecretStore

#: How many provider calls one click runs at once. The vault holds a handful.
USAGE_FANOUT = 4


@dataclass(frozen=True, slots=True)
class CredentialUsageReport:
    """One credential's allowance. `read` carries no secret."""

    credential_id: UUID
    read: UsageRead
    checked_at: datetime


def usage_http_client() -> httpx.AsyncClient:
    """The client a usage check opens. Tests replace this."""
    return httpx.AsyncClient()


def _unavailable(detail: str) -> UsageRead:
    """A read that was not completed, with a fixed sentence."""
    return UsageRead(UsageStatus.UNAVAILABLE, detail)


async def check_credential_usage(
    session: AsyncSession,
    store: SecretStore,
    *,
    user_id: str,
    http: httpx.AsyncClient,
    now: datetime | None = None,
) -> list[CredentialUsageReport]:
    """Read each live credential. Refresh only an expired token a reader will use."""
    moment = now or datetime.now(UTC)
    credentials = await list_credentials(session, user_id=user_id)
    prepared: list[tuple[UserCredential, str | None, UsageRead | None]] = []
    for credential in credentials:
        pair = (credential.provider, credential.kind)
        if pair not in USAGE_READERS:
            prepared.append(
                (
                    credential,
                    None,
                    unsupported_usage(credential.provider, credential.kind),
                )
            )
            continue
        current = credential
        if refresh_due(current, within=timedelta(0), now=moment):
            try:
                refreshed = await refresh_subscription_credential_if_due(
                    session,
                    store,
                    credential_id=current.credential_id,
                    user_id=user_id,
                    within=timedelta(0),
                    http=http,
                )
            except OAuthRefreshRefused:
                prepared.append(
                    (
                        current,
                        None,
                        _unavailable("The sign-in needs to be connected again."),
                    )
                )
                continue
            except (OAuthRefreshUnavailable, CredentialUnusable):
                prepared.append(
                    (
                        current,
                        None,
                        _unavailable("The sign-in could not be refreshed."),
                    )
                )
                continue
            if refreshed is not None:
                current = refreshed
        try:
            secret = await store.get(current.secret_ref)
        except SecretNotFound:
            prepared.append(
                (
                    current,
                    None,
                    _unavailable("The stored credential could not be read."),
                )
            )
            continue
        prepared.append((current, secret, None))

    semaphore = asyncio.Semaphore(USAGE_FANOUT)

    async def one(
        item: tuple[UserCredential, str | None, UsageRead | None],
    ) -> CredentialUsageReport:
        """One credential's report, after the fan-out slot opens for a real read."""
        credential, secret, preset = item
        if preset is not None:
            read = preset
        else:
            assert secret is not None
            async with semaphore:
                read = await read_usage(
                    credential.provider, credential.kind, secret, http=http
                )
        return CredentialUsageReport(credential.credential_id, read, moment)

    return list(await asyncio.gather(*(one(item) for item in prepared)))
