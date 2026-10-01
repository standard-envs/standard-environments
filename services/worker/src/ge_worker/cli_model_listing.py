"""The main VM's `cli-model-listing` sweep: claim requested listings, list each
with the user's own sign-in at the picked version, and write the entry back."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import httpx
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ge_api.db.tables import HarnessReleaseRow, UserCredential
from ge_api.services.credentials import (
    REFRESHABLE,
    CredentialUnusable,
    publish_rotated_sign_in,
    refresh_subscription_credential_if_due,
)
from ge_api.services.user_cli_models import (
    ListingClaim,
    claim_listings,
    drop_credential_listings,
    record_listing,
)
from ge_core.cli_listing import (
    ListingKind,
    ListingResult,
    ListingRow,
    install_release,
    list_anthropic_models,
    list_with_cli,
    listing_row,
    model_to_json,
)
from ge_core.credentials.oauth_refresh import (
    OAuthRefreshRefused,
    OAuthRefreshUnavailable,
)
from ge_core.models.credential import CredentialKind
from ge_core.models.model_providers import MODEL_PROVIDERS
from ge_core.pinned_clis import DigestMismatch
from ge_core.ports.model_gateway import CatalogUnavailableReason
from ge_core.ports.secrets import SecretNotFound, SecretStore

logger = logging.getLogger(__name__)

__all__ = ["LISTING_LEASE", "ListingDeps", "run_listing_sweep"]

#: How long a claimed listing may take (install included) before another sweep
#: may take it over; two expired leases record the listing failed (KTD3).
LISTING_LEASE = timedelta(minutes=10)
#: Rotate a Codex token expiring this soon before the CLI runs with it, so the
#: CLI never needs to refresh it mid-listing.
REFRESH_LEAD = timedelta(hours=1)


@dataclass(frozen=True)
class ListingDeps:
    """What the sweep needs from the worker; tests pass a fake `install`."""

    engine: AsyncEngine
    store: SecretStore
    data_dir: Path
    home_root: Path
    http: httpx.AsyncClient
    install: Callable[..., Path] = install_release


@dataclass(frozen=True)
class _Started:
    """The sign-in a listing runs with, and the secret ref it was read from."""

    secret: str
    secret_ref: str


async def run_listing_sweep(deps: ListingDeps, *, limit: int, enabled: bool) -> int:
    """One sweep: lease up to `limit` requests and list them concurrently.
    Returns how many listings ran; with `enabled` off nothing is claimed."""
    if not enabled:
        return 0
    sessions = async_sessionmaker(deps.engine, expire_on_commit=False)
    async with sessions() as session, session.begin():
        claims = await claim_listings(session, lease=LISTING_LEASE, limit=limit)
    outcomes = await asyncio.gather(
        *(_list_one(deps, sessions, claim) for claim in claims),
        return_exceptions=True,
    )
    for claim, outcome in zip(claims, outcomes, strict=True):
        if isinstance(outcome, BaseException):
            # The lease expires and the next sweep retries, up to two attempts.
            logger.error(
                "cli listing %s %s failed: %s",
                claim.harness,
                claim.version,
                type(outcome).__name__,
            )
    return sum(1 for outcome in outcomes if outcome is True)


async def _list_one(
    deps: ListingDeps, sessions: async_sessionmaker[AsyncSession], claim: ListingClaim
) -> bool:
    """List one claim and write its entry; True when a CLI or API was called."""
    row = listing_row(claim.harness)
    async with sessions() as session:
        credential = await session.get(UserCredential, claim.credential_id)
    if (
        credential is None
        or credential.user_id != claim.user_id
        or credential.revoked_at is not None
    ):
        # Revoked, or never theirs: nothing of it may be listed or kept.
        async with sessions() as session, session.begin():
            await drop_credential_listings(
                session, user_id=claim.user_id, credential_id=claim.credential_id
            )
        return False
    if row is None:
        await _write(
            sessions, claim, _failed(CatalogUnavailableReason.LISTING_UNSUPPORTED)
        )
        return False
    provider = MODEL_PROVIDERS[row.provider_id]
    if credential.provider is not provider.credential_provider:
        await _write(
            sessions, claim, _failed(CatalogUnavailableReason.CREDENTIAL_UNUSABLE)
        )
        return False
    binary: Path | None = None
    if row.kind is ListingKind.CLI:
        async with sessions() as session:
            release = await session.get(
                HarnessReleaseRow, (claim.harness, claim.version)
            )
        if release is None or release.artifact is None:
            await _write(
                sessions, claim, _failed(CatalogUnavailableReason.LISTING_UNSUPPORTED)
            )
            return False
        try:
            binary = await asyncio.to_thread(
                deps.install,
                row,
                version=claim.version,
                artifact=release.artifact,
                data_dir=deps.data_dir,
            )
        except (DigestMismatch, OSError, RuntimeError, ValueError, KeyError):
            await _write(
                sessions, claim, _failed(CatalogUnavailableReason.PROVIDER_UNAVAILABLE)
            )
            return False
    refreshable = (credential.provider, credential.kind) in REFRESHABLE
    if refreshable:
        try:
            async with sessions() as session, session.begin():
                await refresh_subscription_credential_if_due(
                    session,
                    deps.store,
                    credential_id=credential.credential_id,
                    user_id=claim.user_id,
                    within=REFRESH_LEAD,
                    http=deps.http,
                )
        except (CredentialUnusable, OAuthRefreshRefused):
            await _write(
                sessions, claim, _failed(CatalogUnavailableReason.CREDENTIAL_UNUSABLE)
            )
            return False
        except OAuthRefreshUnavailable:
            await _write(
                sessions, claim, _failed(CatalogUnavailableReason.PROVIDER_UNAVAILABLE)
            )
            return False
    lock = (
        _refresh_lock(deps.engine, credential.credential_id)
        if refreshable
        else contextlib.nullcontext()
    )
    async with lock:
        started = await _read_sign_in(sessions, deps.store, claim)
        if started is None:
            await _write(
                sessions, claim, _failed(CatalogUnavailableReason.CREDENTIAL_UNUSABLE)
            )
            return False
        result = await _list(deps, row, binary, claim, credential.kind, started)
        secret_ref = started.secret_ref
        if result.rotated_signin is not None:
            try:
                async with sessions() as session, session.begin():
                    published = await publish_rotated_sign_in(
                        session,
                        deps.store,
                        credential_id=claim.credential_id,
                        user_id=claim.user_id,
                        source_ref=started.secret_ref,
                        blob=result.rotated_signin,
                    )
                    secret_ref = published.secret_ref
            except CredentialUnusable:
                return True  # replaced or revoked meanwhile; that path re-lists
        await _write(sessions, claim, result, secret_ref=secret_ref)
    return True


async def _list(
    deps: ListingDeps,
    row: ListingRow,
    binary: Path | None,
    claim: ListingClaim,
    kind: CredentialKind,
    started: _Started,
) -> ListingResult:
    """Run `row`'s listing with the sign-in: the CLI at its version, or the API."""
    provider = MODEL_PROVIDERS[row.provider_id]
    if row.kind is ListingKind.ANTHROPIC_MODELS_API:
        return await list_anthropic_models(
            provider,
            secret=started.secret,
            kind=kind,
            credential_id=claim.credential_id,
            secret_store=deps.store,
            http=deps.http,
        )
    assert binary is not None
    return await list_with_cli(
        row,
        binary=binary,
        provider=provider,
        secret=started.secret,
        kind=kind,
        home_root=deps.home_root,
    )


async def _read_sign_in(
    sessions: async_sessionmaker[AsyncSession], store: SecretStore, claim: ListingClaim
) -> _Started | None:
    """The live credential's secret and the ref it came from, or None."""
    async with sessions() as session:
        credential = await session.scalar(
            sa.select(UserCredential).where(
                UserCredential.credential_id == claim.credential_id,
                UserCredential.user_id == claim.user_id,
                UserCredential.revoked_at.is_(None),
            )
        )
    if credential is None:
        return None
    try:
        secret = await store.get(credential.secret_ref)
    except SecretNotFound:
        return None
    return _Started(secret=secret, secret_ref=credential.secret_ref)


def _failed(reason: CatalogUnavailableReason) -> ListingResult:
    """A listing that never ran, recorded with why."""
    return ListingResult(reason=reason)


async def _write(
    sessions: async_sessionmaker[AsyncSession],
    claim: ListingClaim,
    result: ListingResult,
    *,
    secret_ref: str | None = None,
) -> None:
    """Record `result` only while the credential is live (and, for a listing,
    still holds the secret it listed with). The credential row is locked first,
    as revoke and replace lock it, before the listing row."""
    async with sessions() as session, session.begin():
        live = sa.select(UserCredential.credential_id).where(
            UserCredential.credential_id == claim.credential_id,
            UserCredential.user_id == claim.user_id,
            UserCredential.revoked_at.is_(None),
        )
        if secret_ref is not None:
            live = live.where(UserCredential.secret_ref == secret_ref)
        if await session.scalar(live.with_for_update(read=True)) is None:
            return
        await record_listing(
            session,
            user_id=claim.user_id,
            harness=claim.harness,
            credential_id=claim.credential_id,
            version=claim.version,
            models=[model_to_json(model) for model in result.models],
            reason=None if result.reason is None else result.reason.value,
            reported_version=result.reported_version,
        )


@contextlib.asynccontextmanager
async def _refresh_lock(
    engine: AsyncEngine, credential_id: UUID
) -> AsyncIterator[None]:
    """Hold `ge:credential-refresh:<id>` on a connection of its own for the run, so
    no platform refresh spends the token the CLI is using; no transaction stays
    open across the CLI."""
    key = f"ge:credential-refresh:{credential_id}"
    async with engine.connect() as connection:
        autocommit = await connection.execution_options(isolation_level="AUTOCOMMIT")
        await autocommit.execute(
            sa.text("SELECT pg_advisory_lock(hashtextextended(:k, 0))"), {"k": key}
        )
        try:
            yield
        finally:
            await autocommit.execute(
                sa.text("SELECT pg_advisory_unlock(hashtextextended(:k, 0))"),
                {"k": key},
            )
