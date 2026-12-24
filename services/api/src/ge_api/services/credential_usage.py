"""One click reads allowance for the caller's own live credentials."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TypedDict, cast
from uuid import UUID

import httpx
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.credentials import StoredCredentialUsage, UserCredential
from ge_api.services.credentials import (
    REFRESHABLE,
    CredentialUnusable,
    list_credentials,
    read_credential,
    read_current_secret,
    refresh_subscription_credential_if_due,
)
from ge_cli_core.scrubber import hint_tail
from ge_core.credentials.oauth_refresh import (
    OAuthRefreshRefused,
    OAuthRefreshUnavailable,
)
from ge_core.credentials.usage import (
    USAGE_READERS,
    StatedBalance,
    UsageBalance,
    UsageRead,
    UsageStatus,
    UsageWindow,
    assigned_key_read,
    read_usage,
    unsupported_usage,
)
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.secrets import SecretNotFound, SecretStore
from ge_core.thread_work import gather_to_end

#: How many provider calls one click runs at once. The vault holds a handful.
USAGE_FANOUT = 4


@dataclass(frozen=True, slots=True)
class CredentialUsageReport:
    """One credential's allowance. `read` carries no secret."""

    credential_id: UUID
    read: UsageRead
    checked_at: datetime
    #: The credential's fingerprint when read; a later secret does not inherit it.
    fingerprint: str
    #: The entered balance the estimate used; a later balance does not inherit it.
    stated: StatedBalance | None = None
    #: Captured before provider I/O; the database refuses a later input generation.
    usage_version: UUID | None = None


def usage_http_client() -> httpx.AsyncClient:
    """The client a usage check opens. Tests replace this."""
    return httpx.AsyncClient()


def _unavailable(detail: str) -> UsageRead:
    """A read that was not completed, with a fixed sentence."""
    return UsageRead(UsageStatus.UNAVAILABLE, detail)


async def _secret_for_read(
    session: AsyncSession,
    store: SecretStore,
    *,
    credential_id: UUID,
    user_id: str,
    http: httpx.AsyncClient,
) -> str | UsageRead:
    """Refresh a sign-in that is expired now, then load the secret the read sends."""
    try:
        credential = await refresh_subscription_credential_if_due(
            session,
            store,
            credential_id=credential_id,
            user_id=user_id,
            within=timedelta(0),
            http=http,
        )
    except OAuthRefreshRefused:
        await session.rollback()
        return _unavailable("The sign-in needs to be connected again.")
    except (OAuthRefreshUnavailable, CredentialUnusable):
        await session.rollback()
        return _unavailable("The sign-in could not be refreshed.")
    except Exception:
        # A vault failure while refreshing is this sign-in, not the click.
        await session.rollback()
        return _unavailable("The sign-in could not be refreshed.")
    if credential is None:
        # Another request may have rotated it while this one waited.
        credential = await read_credential(
            session, credential_id=credential_id, user_id=user_id
        )
    # The lock is transaction-scoped, including when nothing was published.
    await session.commit()
    try:
        _, secret = await read_current_secret(session, store, credential)
        return secret
    except SecretNotFound:
        return _unavailable("The stored credential could not be read.")
    except Exception:
        # A KMS failure is this credential's row. It must not fail the click.
        return _unavailable("The stored credential could not be read.")


async def check_credential_usage(
    session: AsyncSession,
    store: SecretStore,
    *,
    user_id: str,
    http: httpx.AsyncClient,
    now: datetime | None = None,
) -> list[CredentialUsageReport]:
    """Read each live credential. Recheck a subscription when the click reaches it.
    The list transaction ends before those reads, and a refresh commits first."""
    moment = now or datetime.now(UTC)
    # Revoked rows too, so a key assigned a revoked admin key can say so.
    every = list(await list_credentials(session, user_id=user_id, include_revoked=True))
    credentials = [credential for credential in every if credential.revoked_at is None]
    fingerprints = {c.credential_id: c.fingerprint for c in credentials}
    versions = {c.credential_id: c.usage_version for c in credentials}
    stated = {
        c.credential_id: StatedBalance(c.stated_balance, c.stated_balance_on)
        for c in credentials
        if c.stated_balance is not None and c.stated_balance_on is not None
    }
    links = _admin_links(every)
    subjects = [
        (
            credential.credential_id,
            credential.provider,
            credential.kind,
            credential.secret_ref,
        )
        for credential in credentials
    ]
    # The list read is done. End it before any secret load or provider call.
    await session.commit()
    prepared: list[
        tuple[
            UUID,
            CredentialProvider,
            CredentialKind,
            str | None,
            UsageRead | None,
            str | None,
        ]
    ] = []
    for credential_id, provider, kind, secret_ref in subjects:
        if (provider, kind) not in USAGE_READERS:
            prepared.append(
                (
                    credential_id,
                    provider,
                    kind,
                    None,
                    unsupported_usage(provider, kind),
                    None,
                )
            )
            continue
        if (provider, kind) in REFRESHABLE:
            # The due check runs in this credential's read slot, not here.
            prepared.append((credential_id, provider, kind, None, None, secret_ref))
            continue
        # Review (a key replaced mid-check is not read again) does not hold: replacing
        # it changes its fingerprint, so the database drops this check's answer anyway.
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
                    None,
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
                    None,
                )
            )
            continue
        prepared.append((credential_id, provider, kind, secret, None, None))

    semaphore = asyncio.Semaphore(USAGE_FANOUT)
    session_gate = asyncio.Lock()

    async def one(
        item: tuple[
            UUID,
            CredentialProvider,
            CredentialKind,
            str | None,
            UsageRead | None,
            str | None,
        ],
    ) -> CredentialUsageReport:
        """One credential's report, after the fan-out slot opens for a real read."""
        credential_id, provider, kind, secret, preset, secret_ref = item
        if preset is not None:
            read = preset
        else:
            async with semaphore:
                if secret_ref is not None:
                    async with session_gate:
                        loaded = await _secret_for_read(
                            session,
                            store,
                            credential_id=credential_id,
                            user_id=user_id,
                            http=http,
                        )
                    if isinstance(loaded, UsageRead):
                        return CredentialUsageReport(
                            credential_id,
                            loaded,
                            moment,
                            fingerprints[credential_id],
                            stated.get(credential_id),
                            versions[credential_id],
                        )
                    secret = loaded
                assert secret is not None
                try:
                    read = await read_usage(
                        provider,
                        kind,
                        secret,
                        http=http,
                        stated=stated.get(credential_id),
                    )
                except Exception:
                    read = _unavailable("The provider did not answer.")
        return CredentialUsageReport(
            credential_id,
            read,
            moment,
            fingerprints[credential_id],
            stated.get(credential_id),
            versions[credential_id],
        )

    reports = await gather_to_end(one(item) for item in prepared)
    return _with_assigned_spend(reports, links)


@dataclass(frozen=True, slots=True)
class _AdminLink:
    """An API key's assigned admin key, as the usage check needs it."""

    tail: str | None
    admin_id: UUID
    admin_label: str
    admin_live: bool


def _admin_links(credentials: list[UserCredential]) -> dict[UUID, _AdminLink]:
    """Each live API key's assigned admin key, resolved from the owner's rows."""
    by_id = {credential.credential_id: credential for credential in credentials}
    links: dict[UUID, _AdminLink] = {}
    for credential in credentials:
        if credential.revoked_at is not None or credential.admin_credential_id is None:
            continue
        admin = by_id.get(credential.admin_credential_id)
        if admin is None:
            continue
        links[credential.credential_id] = _AdminLink(
            hint_tail(credential.hint),
            admin.credential_id,
            admin.label,
            admin.revoked_at is None,
        )
    return links


def _with_assigned_spend(
    reports: list[CredentialUsageReport], links: dict[UUID, _AdminLink]
) -> list[CredentialUsageReport]:
    """Give each assigned API key the spend its admin key's one read found for it."""
    reads = {report.credential_id: report.read for report in reports}
    return [
        replace(
            report,
            read=assigned_key_read(
                link.tail,
                link.admin_label,
                reads.get(link.admin_id) if link.admin_live else None,
            ),
        )
        if (link := links.get(report.credential_id)) is not None
        else report
        for report in reports
    ]


class _StoredWindow(TypedDict):
    """One plan window as `store_usage_reports` writes it."""

    label: str
    used_percent: float
    remaining_percent: float
    resets_at: str | None


def _window_from(stored: _StoredWindow) -> UsageWindow:
    """A stored plan window back as the reader's type."""
    resets = stored["resets_at"]
    return UsageWindow(
        stored["label"],
        stored["used_percent"],
        stored["remaining_percent"],
        datetime.fromisoformat(resets) if resets else None,
    )


def _money_json(balance: UsageBalance | None) -> dict[str, str] | None:
    """A money chip as stored; the amount stays a decimal string."""
    if balance is None:
        return None
    return {
        "amount": balance.amount,
        "currency": balance.currency,
        "label": balance.label,
    }


def _money_from(stored: dict[str, str] | None) -> UsageBalance | None:
    """A stored money chip back as the reader's type."""
    if stored is None:
        return None
    return UsageBalance(stored["amount"], stored["currency"], stored["label"])


async def store_usage_reports(
    session: AsyncSession, reports: list[CredentialUsageReport], *, user_id: str
) -> None:
    """Store the authenticated owner's reports in a report-only transaction.
    Commit or roll back before any credential mutation or another owner's write."""
    if not reports:
        return
    rows = [
        {
            "credential_id": report.credential_id,
            "fingerprint": report.fingerprint,
            "usage_version": report.usage_version,
            "status": report.read.status.value,
            "detail": report.read.detail,
            "windows": [
                {
                    "label": window.label,
                    "used_percent": window.used_percent,
                    "remaining_percent": window.remaining_percent,
                    "resets_at": (
                        window.resets_at.isoformat() if window.resets_at else None
                    ),
                }
                for window in report.read.windows
            ],
            "balance": _money_json(report.read.balance),
            "spent": _money_json(report.read.spent),
            "checked_at": report.checked_at,
            "stated_balance": report.stated.amount if report.stated else None,
            "stated_balance_on": report.stated.on if report.stated else None,
        }
        for report in reports
    ]
    statement = insert(StoredCredentialUsage).values(rows)
    await session.execute(
        sa.text("SELECT set_config('ge.credential_usage_owner', :user_id, true)"),
        {"user_id": user_id},
    )
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=[StoredCredentialUsage.credential_id],
            set_={
                column: statement.excluded[column]
                for column in (
                    "fingerprint",
                    "usage_version",
                    "status",
                    "detail",
                    "windows",
                    "balance",
                    "spent",
                    "checked_at",
                    "stated_balance",
                    "stated_balance_on",
                )
            },
        )
    )


async def stored_usage_reports(
    session: AsyncSession, *, user_id: str
) -> list[CredentialUsageReport]:
    """The owner's last reads for live credentials whose secret and entered balance
    have not changed since."""
    # Review: a changed admin-key assignment or a replaced admin-key secret keeps the
    # read. It is the timestamped last check of this same key's own spend, which the
    # owner asked to keep until the next click.
    rows = await session.scalars(
        sa.select(StoredCredentialUsage)
        .join(
            UserCredential,
            UserCredential.credential_id == StoredCredentialUsage.credential_id,
        )
        .where(
            UserCredential.user_id == user_id,
            UserCredential.revoked_at.is_(None),
            UserCredential.usage_version == StoredCredentialUsage.usage_version,
            UserCredential.fingerprint == StoredCredentialUsage.fingerprint,
            UserCredential.stated_balance.is_not_distinct_from(
                StoredCredentialUsage.stated_balance
            ),
            UserCredential.stated_balance_on.is_not_distinct_from(
                StoredCredentialUsage.stated_balance_on
            ),
        )
    )
    return [
        CredentialUsageReport(
            row.credential_id,
            UsageRead(
                UsageStatus(row.status),
                row.detail,
                tuple(
                    _window_from(window)
                    for window in cast("list[_StoredWindow]", row.windows)
                ),
                _money_from(row.balance),
                _money_from(row.spent),
            ),
            row.checked_at,
            row.fingerprint,
            _stated_from(row.stated_balance, row.stated_balance_on),
            row.usage_version,
        )
        for row in rows
    ]


def _stated_from(amount: Decimal | None, on: date | None) -> StatedBalance | None:
    """The entered balance a stored read used, when it used one."""
    return None if amount is None or on is None else StatedBalance(amount, on)
