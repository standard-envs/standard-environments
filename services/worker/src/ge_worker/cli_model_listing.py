"""The main VM's `cli-model-listing` sweep: claim requested listings, list each
with the CLI the image baked and the user's own sign-in, and save the entry."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import httpx
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import UserCredential
from ge_api.services.credentials import (
    REFRESHABLE,
    CredentialUnusable,
    publish_rotated_sign_in,
    refresh_lock_key,
    refresh_subscription_credential_if_due,
)
from ge_api.services.user_cli_models import (
    ListingClaim,
    claim_listings,
    drop_credential_listings,
    next_listing_delay,
    record_listing,
)
from ge_api.services.worker_wakes import worker_wakes
from ge_core.cli_listing import (
    ListingCause,
    ListingKind,
    ListingResult,
    ListingRow,
    baked_binary,
    list_models_api,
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
from ge_core.pinned_clis import sweep_homes
from ge_core.ports.model_gateway import CatalogUnavailableReason
from ge_core.ports.secrets import SecretNotFound, SecretStore

logger = logging.getLogger(__name__)

__all__ = [
    "LISTING_LEASE",
    "ListingDeps",
    "run_listing_consumer",
    "run_listing_sweep",
]

LISTING_QUEUE_SUBJECT = "queue:cli-model-listing"
#: SQLSTATE of a NOWAIT read that found its row locked by another transaction.
LOCK_NOT_AVAILABLE = "55P03"

#: How long a claimed listing may take before another sweep may take it over;
#: a request whose two leases both expired is recorded failed.
LISTING_LEASE = timedelta(minutes=10)
#: Rotate a Codex token expiring this soon before the CLI runs with it, so the
#: CLI never needs to refresh it mid-listing.
REFRESH_LEAD = timedelta(hours=1)
#: A rotated sign-in exists only in memory once the CLI's home is gone, so
#: publishing it is retried before the token is given up.
PUBLISH_ATTEMPTS = 3
PUBLISH_RETRY_DELAY_SECONDS = 1.0


@dataclass(frozen=True)
class ListingDeps:
    """What the sweep needs from the worker; tests pass a fake `binary_for`."""

    sessions: async_sessionmaker[AsyncSession]
    store: SecretStore
    home_root: Path
    http: httpx.AsyncClient
    binary_for: Callable[[ListingRow], Path | None] = baked_binary


@dataclass(frozen=True)
class _Started:
    """The sign-in a listing runs with, and the secret ref it was read from."""

    secret: str
    secret_ref: str


def _lock_refused(error: Exception) -> bool:
    """Whether a queue read's NOWAIT lock was refused (SQLSTATE 55P03)."""
    return (
        isinstance(error, sa.exc.DBAPIError)
        and getattr(error.orig, "sqlstate", None) == LOCK_NOT_AVAILABLE
    )


async def _wait_for_listing_change(
    changed: asyncio.Event, stop: asyncio.Event, delay: float | None
) -> None:
    """Wait for a committed request, shutdown, or an actual lease/retry deadline."""
    waits = [asyncio.create_task(event.wait()) for event in (changed, stop)]
    try:
        await asyncio.wait(waits, timeout=delay, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for wait in waits:
            wait.cancel()
        await asyncio.gather(*waits, return_exceptions=True)


async def run_listing_consumer(
    sessions: async_sessionmaker[AsyncSession],
    list_pending: Callable[[], Awaitable[int]],
    stop: asyncio.Event,
) -> None:
    """Drain requests on startup and reconnect, retaining expired-lease recovery."""
    # Review: "no row ends a long failure wait" was shown invalid: the next request's
    # notice does and its passes repeat until none waits; production logs since
    # 2026-10-28 show a longest run of 1 failed pass (Code rule 12).
    backoff = 1.0
    # Display prepares one projection per pass; listings claim a batch per sweep.
    # Both use WorkerWakes and own their queue-specific deadlines.
    with worker_wakes.subscription([LISTING_QUEUE_SUBJECT]) as changed:
        while not stop.is_set():
            changed.clear()
            delay = None
            if worker_wakes.available:
                try:
                    if await list_pending():
                        backoff = 1.0
                        continue
                    async with sessions() as session:
                        delay = await next_listing_delay(session)
                    backoff = 1.0
                except Exception as exc:  # noqa: BLE001 -- retry a failed queue operation
                    if _lock_refused(exc):
                        logger.warning("cli listing queue row locked; retrying")
                    else:
                        logger.exception("cli listing queue unavailable")
                    delay, backoff = backoff, backoff * 2
            await _wait_for_listing_change(changed, stop, delay)


async def run_listing_sweep(deps: ListingDeps, *, limit: int) -> int:
    """One sweep: lease up to `limit` requests and list them concurrently.
    Returns how many listings ran; the caller decides whether this host lists."""
    # A listing killed mid-run leaves its seeded sign-in; nothing else sweeps them
    await asyncio.to_thread(sweep_homes, deps.home_root)
    async with deps.sessions() as session, session.begin():
        claims = await claim_listings(session, lease=LISTING_LEASE, limit=limit)
    outcomes = await asyncio.gather(
        *(_list_one(deps, claim) for claim in claims),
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


async def _list_one(deps: ListingDeps, claim: ListingClaim) -> bool:
    """List one claim and write its entry; True when a CLI or API was called."""
    sessions = deps.sessions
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
            sessions,
            claim,
            _failed(
                CatalogUnavailableReason.CREDENTIAL_UNUSABLE,
                ListingCause.WRONG_PROVIDER,
            ),
        )
        return False
    binary: Path | None = None
    if row.kind is ListingKind.CLI:
        binary = deps.binary_for(row)
        if binary is None:
            # This host's image bakes no such CLI; only the main VM lists.
            await _write(
                sessions, claim, _failed(CatalogUnavailableReason.LISTING_UNSUPPORTED)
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
        except (CredentialUnusable, OAuthRefreshRefused) as exc:
            # The refusal's message is written by our code, never token text, and
            # says why.
            await _write(
                sessions,
                claim,
                _failed(
                    CatalogUnavailableReason.CREDENTIAL_UNUSABLE,
                    ListingCause.REFRESH_REFUSED,
                ),
                detail=str(exc),
            )
            return False
        except OAuthRefreshUnavailable as exc:
            await _write(
                sessions,
                claim,
                _failed(CatalogUnavailableReason.PROVIDER_UNAVAILABLE),
                detail=str(exc),
            )
            return False
    lock = (
        _refresh_lock(sessions, credential.credential_id)
        if refreshable
        else contextlib.nullcontext()
    )
    async with lock:
        started = await _read_sign_in(sessions, deps.store, claim)
        if started is None:
            # `_write` never records a revoked credential, so what it records here
            # is a live credential whose secret the vault no longer holds.
            await _write(
                sessions,
                claim,
                _failed(
                    CatalogUnavailableReason.CREDENTIAL_UNUSABLE,
                    ListingCause.SIGNIN_MISSING,
                ),
            )
            return False
        result = await _list(deps, row, binary, claim, credential.kind, started)
        secret_ref = started.secret_ref
        if result.rotated_signin is not None:
            try:
                secret_ref = await _publish(deps, claim, started, result.rotated_signin)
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
    """Run `row`'s listing with the sign-in: the baked CLI, or the API."""
    provider = MODEL_PROVIDERS[row.provider_id]
    if row.kind is ListingKind.MODELS_API:
        return await list_models_api(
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


async def _publish(
    deps: ListingDeps, claim: ListingClaim, started: _Started, blob: str
) -> str:
    """Publish the sign-in the CLI rotated, retrying a transient failure; returns the
    secret ref now current. A replaced or revoked credential raises at once."""
    for attempt in range(1, PUBLISH_ATTEMPTS + 1):
        try:
            async with deps.sessions() as session, session.begin():
                published = await publish_rotated_sign_in(
                    session,
                    deps.store,
                    credential_id=claim.credential_id,
                    user_id=claim.user_id,
                    source_ref=started.secret_ref,
                    blob=blob,
                )
                return published.secret_ref
        except CredentialUnusable:
            raise
        except Exception as error:
            if attempt == PUBLISH_ATTEMPTS:
                # The CLI spent the old token; its owner must sign in again.
                logger.error(
                    "rotated sign-in for %s not published: %s",
                    claim.credential_id,
                    type(error).__name__,
                )
                return started.secret_ref
            await asyncio.sleep(PUBLISH_RETRY_DELAY_SECONDS * attempt)
    raise AssertionError("unreachable")


def _stored_version(claim: ListingClaim, result: ListingResult) -> str:
    """The versions key for `result`: `*` for an unversioned list, else the binary's."""
    listed = listing_row(claim.harness)
    if listed is not None and not listed.per_version:
        return claim.version
    return result.reported_version or claim.version


def _failed(
    reason: CatalogUnavailableReason, cause: ListingCause | None = None
) -> ListingResult:
    """A listing that never ran, recorded with why."""
    return ListingResult(reason=reason, cause=cause)


async def _write(
    sessions: async_sessionmaker[AsyncSession],
    claim: ListingClaim,
    result: ListingResult,
    *,
    secret_ref: str | None = None,
    detail: str | None = None,
) -> None:
    """Record `result` while the credential is live and holds the secret it listed
    with, locking its row as revoke and replace do, and log each recorded failure."""
    version = _stored_version(claim, result)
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
            # A per-release list is named by the binary's version. An
            # unversioned list stays at the requested key, which is `*`.
            version=version,
            models=[model_to_json(model) for model in result.models],
            reason=None if result.reason is None else result.reason.value,
            reported_version=result.reported_version,
            cause=None if result.cause is None else result.cause.value,
        )
    if result.reason is not None:
        # The line holds ids and our own words, never token, vault or stderr text.
        logger.warning(
            "listing failed harness=%s version=%s credential=%s reason=%s "
            "cause=%s exit=%s detail=%s",
            claim.harness,
            version,
            claim.credential_id,
            result.reason.value,
            None if result.cause is None else result.cause.value,
            result.exit_status,
            detail,
        )


@contextlib.asynccontextmanager
async def _refresh_lock(
    sessions: async_sessionmaker[AsyncSession], credential_id: UUID
) -> AsyncIterator[None]:
    """Hold this credential's refresh lock on an autocommit connection for the run,
    so no platform refresh spends the token the CLI uses; no transaction stays open."""
    key = refresh_lock_key(credential_id)
    async with sessions() as session:
        connection = await session.connection(
            execution_options={"isolation_level": "AUTOCOMMIT"}
        )
        await connection.execute(
            sa.text("SELECT pg_advisory_lock(hashtextextended(:k, 0))"), {"k": key}
        )
        try:
            yield
        finally:
            await connection.execute(
                sa.text("SELECT pg_advisory_unlock(hashtextextended(:k, 0))"),
                {"k": key},
            )
