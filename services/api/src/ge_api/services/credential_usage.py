"""One click reads allowance for the caller's own live credentials."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.credentials import (
    CredentialUnusable,
    list_credentials,
    read_credential,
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
from ge_core.models.credential import CredentialKind, CredentialProvider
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
    """Read each live credential. Refresh only an expired token a reader will use.
    The list transaction ends before those reads, and a refresh commits first."""
    moment = now or datetime.now(UTC)
    credentials = list(await list_credentials(session, user_id=user_id))
    subjects = [
        (
            credential.credential_id,
            credential.provider,
            credential.kind,
            credential.secret_ref,
            refresh_due(credential, within=timedelta(0), now=moment),
        )
        for credential in credentials
    ]
    # The list read is done. End it before any secret load or provider call.
    await session.commit()
    prepared: list[
        tuple[UUID, CredentialProvider, CredentialKind, str | None, UsageRead | None]
    ] = []
    for credential_id, provider, kind, secret_ref, due in subjects:
        if (provider, kind) not in USAGE_READERS:
            prepared.append(
                (
                    credential_id,
                    provider,
                    kind,
                    None,
                    unsupported_usage(provider, kind),
                )
            )
            continue
        if due:
            try:
                refreshed = await refresh_subscription_credential_if_due(
                    session,
                    store,
                    credential_id=credential_id,
                    user_id=user_id,
                    within=timedelta(0),
                    http=http,
                )
            except OAuthRefreshRefused:
                await session.rollback()
                prepared.append(
                    (
                        credential_id,
                        provider,
                        kind,
                        None,
                        _unavailable("The sign-in needs to be connected again."),
                    )
                )
                continue
            except (OAuthRefreshUnavailable, CredentialUnusable):
                await session.rollback()
                prepared.append(
                    (
                        credential_id,
                        provider,
                        kind,
                        None,
                        _unavailable("The sign-in could not be refreshed."),
                    )
                )
                continue
            except Exception:
                # A vault failure while refreshing is this sign-in, not the click.
                await session.rollback()
                prepared.append(
                    (
                        credential_id,
                        provider,
                        kind,
                        None,
                        _unavailable("The sign-in could not be refreshed."),
                    )
                )
                continue
            if refreshed is not None:
                secret_ref = refreshed.secret_ref
            else:
                # Another request may have rotated it while this one waited.
                secret_ref = (
                    await read_credential(
                        session, credential_id=credential_id, user_id=user_id
                    )
                ).secret_ref
            # The lock is transaction-scoped, including when nothing was published.
            await session.commit()
        try:
            secret = await store.get(secret_ref)
        except SecretNotFound:
            prepared.append(
                (
                    credential_id,
                    provider,
                    kind,
                    None,
                    _unavailable("The stored credential could not be read."),
                )
            )
            continue
        except Exception:
            # A KMS failure is this credential's row. It must not fail the click.
            prepared.append(
                (
                    credential_id,
                    provider,
                    kind,
                    None,
                    _unavailable("The stored credential could not be read."),
                )
            )
            continue
        prepared.append((credential_id, provider, kind, secret, None))

    semaphore = asyncio.Semaphore(USAGE_FANOUT)

    async def one(
        item: tuple[
            UUID, CredentialProvider, CredentialKind, str | None, UsageRead | None
        ],
    ) -> CredentialUsageReport:
        """One credential's report, after the fan-out slot opens for a real read."""
        credential_id, provider, kind, secret, preset = item
        if preset is not None:
            read = preset
        else:
            assert secret is not None
            async with semaphore:
                try:
                    read = await read_usage(provider, kind, secret, http=http)
                except Exception:
                    read = _unavailable("The provider did not answer.")
        return CredentialUsageReport(credential_id, read, moment)

    return list(await asyncio.gather(*(one(item) for item in prepared)))
