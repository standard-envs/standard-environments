"""The main VM's `cli-model-listing` sweep: claim requested group listings, list each
with the CLI the image baked and the group's sign-ins in turn, and save its entry."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID

import httpx
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.clock import database_now
from ge_api.db.tables import UserCredential
from ge_api.services.credentials import (
    REFRESHABLE,
    CredentialUnusable,
    credential_health,
    publish_rotated_sign_in,
    read_current_secret,
    refresh_lock_key,
    refresh_subscription_credential_if_due,
    renewal_left,
)
from ge_api.services.user_cli_models import (
    UNVERSIONED,
    ListingClaim,
    claim_listings,
    drop_listing_group,
    last_listed_with,
    next_listing_delay,
    read_listing,
    record_listing,
    renew_listing_lease,
    request_unlisted_groups,
    unusable_sign_ins,
)
from ge_api.services.worker_wakes import worker_wakes
from ge_cli_core.models.model_providers import MODEL_PROVIDERS, ModelProvider
from ge_core.adapters.cheaperinference_catalog import contains_secret
from ge_core.cli_listing import (
    ListingCause,
    ListingKind,
    ListingResult,
    ListingRow,
    baked_binary,
    baked_version,
    list_models_api,
    list_with_cli,
    listing_provider_id,
    listing_row,
    model_to_json,
)
from ge_core.credentials.oauth_refresh import (
    OAuthRefreshRefused,
    OAuthRefreshUnavailable,
)
from ge_core.models.credential import (
    RUNNABLE_HEALTH,
    CredentialHealth,
    CredentialKind,
    credential_source_for,
)
from ge_core.pinned_clis import sweep_homes
from ge_core.ports.model_gateway import (
    CatalogUnavailableReason,
    FreshnessRequirement,
    ModelCredentialRef,
    ModelGateway,
    retryable_catalog_failure,
)
from ge_core.ports.secrets import SecretNotFound, SecretStore

logger = logging.getLogger(__name__)

__all__ = [
    "LISTING_LEASE",
    "ListingDeps",
    "request_stale_listings",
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
    gateway_for: Callable[[], ModelGateway]
    binary_for: Callable[[ListingRow], Path | None] = baked_binary


@dataclass(frozen=True)
class _Started:
    """The sign-in a listing runs with, and the secret ref it was read from."""

    secret: str
    secret_ref: str
    health: CredentialHealth


@dataclass(frozen=True)
class _Attempt:
    """One sign-in's try at its group's listing."""

    credential_id: UUID
    result: ListingResult
    #: The secret ref the CLI or API ran with; None when neither ran.
    secret_ref: str | None = None
    #: The login the try began with; a refusal is kept only while the sign-in holds it.
    fingerprint: str | None = None
    #: A refresh error's own message, for the failure line.
    detail: str | None = None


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
    start: Callable[[datetime], Awaitable[int]] | None = None,
    lanes: int = 1,
) -> None:
    """Drain requests in `lanes` independent lanes on startup and reconnect, retaining
    expired-lease recovery, while `start` runs beside them until it passes once."""
    drains = [
        asyncio.create_task(_drain_lane(sessions, list_pending, stop))
        for _ in range(lanes)
    ]
    tasks = (
        drains
        if start is None
        else [*drains, asyncio.create_task(_start_pass(sessions, start, stop))]
    )
    try:
        await asyncio.gather(*drains)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _drain_lane(
    sessions: async_sessionmaker[AsyncSession],
    list_pending: Callable[[], Awaitable[int]],
    stop: asyncio.Event,
) -> None:
    """Drain on this lane's own wake until shutdown, so a long group in another lane
    delays none of this lane's claims; `claim_listings` leases one request per user."""
    # Review: "no row ends a long failure wait" was shown invalid: the next request's
    # notice does and its passes repeat until none waits; production logs since
    # 2026-10-28 show a longest run of 1 failed pass (Code rule 12).
    backoff = 1.0
    # Display prepares one projection per pass; a listing lane runs one sweep per pass.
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
                except ListingProviderUnavailable as exc:
                    try:
                        async with sessions() as session, session.begin():
                            for claim in exc.claims:
                                # Review (PR 2594): the lease is the retry deadline;
                                # any lane may claim it afterward under the row lock.
                                await renew_listing_lease(
                                    session,
                                    claim=claim,
                                    lease=timedelta(
                                        seconds=2.0 ** (claim.attempts - 1)
                                    ),
                                )
                    except Exception:  # noqa: BLE001 -- the original lease recovers
                        logger.exception("cli listing retry lease unavailable")
                        delay, backoff = backoff, backoff * 2
                    else:
                        backoff = 1.0
                        continue
                except Exception as exc:  # noqa: BLE001 -- retry a failed queue operation
                    if _lock_refused(exc):
                        logger.warning("cli listing queue row locked; retrying")
                    else:
                        logger.exception("cli listing queue unavailable")
                    delay, backoff = backoff, backoff * 2
            await _wait_for_listing_change(changed, stop, delay)


async def _start_pass(
    sessions: async_sessionmaker[AsyncSession],
    start: Callable[[datetime], Awaitable[int]],
    stop: asyncio.Event,
) -> None:
    """Run `start` until it passes once, waiting 1, 2, 4 ... s after each failure with
    no ceiling (Code rule 12); no drain waits on it, so a failing CLI delays none."""
    backoff = 1.0
    started_at: datetime | None = None
    while not stop.is_set():
        try:
            if started_at is None:
                async with sessions() as session:
                    started_at = await database_now(session)
            await start(started_at)
            return
        except Exception:  # noqa: BLE001 -- retry a failed start pass
            logger.exception("cli listing start pass failed; retrying")
        await _wait_to_retry_start(stop, backoff)
        backoff *= 2


async def _wait_to_retry_start(stop: asyncio.Event, delay: float) -> None:
    """Wait `delay` seconds before the start pass runs again, or until shutdown."""
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), delay)


async def request_stale_listings(
    sessions: async_sessionmaker[AsyncSession],
    *,
    home_root: Path,
    started_at: datetime,
    binary_for: Callable[[ListingRow], Path | None] = baked_binary,
) -> int:
    """Queue untried groups and public-provider keys at startup; fail after the
    asks commit if a baked CLI reported no version."""
    baked: dict[str, str] = {}
    unprobed: list[str] = []
    # Review (2026-11-18), shown invalid: no two `USER_LISTED` providers share a harness
    # (one each for codex, claude-code, antigravity-cli, grok-build, cursor-cli and
    # muse-code); if two did, the start pass would only probe that CLI twice at start.
    for provider in MODEL_PROVIDERS.values():
        harness = listing_provider_id(provider)
        row = listing_row(harness)
        if row is None:
            continue
        if not row.per_version:
            baked[harness] = UNVERSIONED
            continue
        binary = binary_for(row)
        if binary is None:
            continue
        version = await baked_version(row, binary=binary, home_root=home_root)
        if version is None:
            unprobed.append(harness)
        else:
            baked[harness] = version
    async with sessions() as session, session.begin():
        queued = await request_unlisted_groups(
            session, baked=baked, started_at=started_at
        )
    logger.info("cli listing start pass queued %d groups", queued)
    if unprobed:
        # The consumer runs the pass again, which queues these CLIs' groups once each
        # reports its version.
        raise RuntimeError(f"no version from the baked {', '.join(unprobed)} CLI")
    return queued


class ListingProviderUnavailable(RuntimeError):
    """Listings failed transiently and their requests remain leased."""

    def __init__(self, claims: Sequence[ListingClaim]) -> None:
        """Carry the failed claims to the lane that owns their backoff."""
        super().__init__("provider unavailable; listings remain queued")
        self.claims = claims


async def run_listing_sweep(deps: ListingDeps, *, limit: int) -> int:
    """List up to `limit` requests; return the count, or raise
    `ListingProviderUnavailable` when a provider failure needs a retry."""
    # A listing killed mid-run leaves its seeded sign-in; nothing else sweeps them
    await asyncio.to_thread(sweep_homes, deps.home_root)
    async with deps.sessions() as session, session.begin():
        claims = await claim_listings(session, lease=LISTING_LEASE, limit=limit)
    outcomes = await asyncio.gather(
        *(_list_one(deps, claim) for claim in claims),
        return_exceptions=True,
    )
    transient: list[ListingClaim] = []
    for claim, outcome in zip(claims, outcomes, strict=True):
        if isinstance(outcome, ListingProviderUnavailable):
            transient.extend(outcome.claims)
            continue
        if isinstance(outcome, BaseException):
            # The lease expires and the next sweep retries, up to two attempts.
            logger.error(
                "cli listing %s %s failed: %s",
                claim.harness,
                claim.version,
                type(outcome).__name__,
            )
    if transient:
        raise ListingProviderUnavailable(transient)
    return sum(1 for outcome in outcomes if outcome is True)


async def _list_one(deps: ListingDeps, claim: ListingClaim) -> bool:
    """List one claimed group with its sign-ins in turn until one lists, and record
    the group once; True when a CLI or API was called."""
    sessions = deps.sessions
    unsupported = _failed(CatalogUnavailableReason.LISTING_UNSUPPORTED)
    row = listing_row(claim.harness)
    if row is None:
        # Review (2026-11-17), shown invalid: both unrun branches log no cause, and
        # the line's harness tells them apart, since only a harness with no listing
        # row reaches this one and only a CLI row reaches the baked-binary check.
        # Review (2026-11-18), shown invalid: a live sign-in check here could not keep
        # the group empty, as two ended leases store `listing_timed_out` unchecked and
        # a revoke's `forget_sign_in` never reaches a harness with no listing row.
        # Only a request queued before its CLI lost that row gets here.
        await _write(sessions, claim, unsupported, ())
        return False
    sign_ins = await _sign_ins(sessions, claim, MODEL_PROVIDERS[row.provider_id])
    if not sign_ins:
        # Every sign-in of the group is revoked: nothing of it may be listed or kept.
        async with sessions() as session, session.begin():
            await drop_listing_group(
                session,
                user_id=claim.user_id,
                harness=claim.harness,
                kind=claim.kind,
                sign_in=claim.sign_in,
            )
        return False
    binary: Path | None = None
    if row.kind is ListingKind.CLI:
        binary = deps.binary_for(row)
        if binary is None:
            # This host has no such CLI; retain any good list and record the failure.
            await _write(sessions, claim, unsupported, (), found=sign_ins)
            return False
    attempts: list[_Attempt] = []
    for credential_id in sign_ins:
        if attempts:
            # Tries run one after another, so the sweep renews the lease before each
            # try after the first.
            async with sessions() as session, session.begin():
                await renew_listing_lease(session, claim=claim, lease=LISTING_LEASE)
        attempt = await _attempt(deps, claim, row, binary, credential_id)
        if attempt is None:
            async with sessions() as session, session.begin():
                await _end_lease(session, claim)
            return True
        attempts.append(attempt)
        if attempt.result.reason is None:
            break
    shown = attempts[-1]
    if shown.result.reason is not None:
        # A refused sign-in reads its refusal from `unusable`, so the sweep stores the
        # group's first failure that is not a refusal, which its other sign-ins read.
        shown = next(
            (
                attempt
                for attempt in attempts
                if attempt.result.reason
                is not CatalogUnavailableReason.CREDENTIAL_UNUSABLE
            ),
            shown,
        )
    await _write(sessions, claim, shown.result, attempts)
    if retryable_catalog_failure(shown.result.reason):
        raise ListingProviderUnavailable([claim])
    return any(attempt.secret_ref is not None for attempt in attempts)


async def _sign_ins(
    sessions: async_sessionmaker[AsyncSession],
    claim: ListingClaim,
    provider: ModelProvider,
) -> list[UUID]:
    """The group's live sign-ins in asking, lister, newest and refused order;
    a per-key group uses its one key."""
    live_keys = [
        UserCredential.user_id == claim.user_id,
        UserCredential.provider == provider.credential_provider,
        UserCredential.kind == claim.kind,
        UserCredential.revoked_at.is_(None),
    ]
    if claim.sign_in is not None:
        live_keys.append(UserCredential.credential_id == claim.sign_in)
    async with sessions() as session:
        live = list(
            await session.scalars(
                sa.select(UserCredential.credential_id)
                .where(*live_keys)
                .order_by(
                    UserCredential.created_at.desc(), UserCredential.credential_id
                )
            )
        )
        held = await read_listing(session, user_id=claim.user_id, harness=claim.harness)
    versions = {} if held is None else held.versions
    lister = last_listed_with(versions, claim.key)
    refused = unusable_sign_ins(versions, claim.key)
    asked = [str(sign_in) for sign_in in claim.asked]

    def rank(credential_id: UUID) -> tuple[int, int]:
        """Where this sign-in comes in the trying order."""
        key = str(credential_id)
        if key in asked:
            return 0, asked.index(key)
        if key == lister:
            return 1, 0
        return (3 if key in refused else 2), 0

    return sorted(live, key=rank)


async def _attempt(
    deps: ListingDeps,
    claim: ListingClaim,
    row: ListingRow,
    binary: Path | None,
    credential_id: UUID,
) -> _Attempt | None:
    """One sign-in's listing of the group: refresh it if due, then list under its
    refresh lock and publish any rotation; None if replaced or revoked meanwhile."""
    sessions = deps.sessions
    # Review (2026-11-18), shown invalid: a replace after this read clears the sign-in
    # from `unusable` and adds it to `asked` on the group's unleased request, left
    # queued by this run's record. Asked after others, it is tried only if none lists
    # (one list serves the kind), and its refusal is stored under the new fingerprint.
    async with sessions() as session:
        login = await session.scalar(
            sa.select(UserCredential.fingerprint).where(
                UserCredential.credential_id == credential_id,
                UserCredential.user_id == claim.user_id,
            )
        )
    provider = MODEL_PROVIDERS[row.provider_id].credential_provider
    refreshable = (provider, claim.kind) in REFRESHABLE
    if refreshable:
        try:
            async with sessions() as session, session.begin():
                await refresh_subscription_credential_if_due(
                    session,
                    deps.store,
                    credential_id=credential_id,
                    user_id=claim.user_id,
                    within=REFRESH_LEAD,
                    http=deps.http,
                )
        except (CredentialUnusable, OAuthRefreshRefused) as exc:
            # Review (2026-11-17), shown invalid: each message here is a fixed string,
            # a field name, an HTTP status or the sign-in's own label (credentials.py,
            # oauth_refresh.py, grok_session.py); none quotes the secret.
            vault_miss = isinstance(exc.__cause__, SecretNotFound)
            refused = _failed(
                CatalogUnavailableReason.CREDENTIAL_UNUSABLE,
                ListingCause.SIGNIN_MISSING
                if vault_miss
                else ListingCause.REFRESH_REFUSED,
            )
            return _Attempt(credential_id, refused, fingerprint=login, detail=str(exc))
        except OAuthRefreshUnavailable as exc:
            unavailable = _failed(CatalogUnavailableReason.PROVIDER_UNAVAILABLE)
            return _Attempt(
                credential_id, unavailable, fingerprint=login, detail=str(exc)
            )
    lock = (
        _refresh_lock(sessions, credential_id)
        if refreshable
        else contextlib.nullcontext()
    )
    async with lock:
        if refreshable and await _being_renewed(sessions, credential_id):
            # A refinement job's request spent the saved sign-in and saves the next one.
            return _Attempt(
                credential_id,
                _failed(CatalogUnavailableReason.PROVIDER_UNAVAILABLE),
                fingerprint=login,
                detail="another renewal of this sign-in is under way",
            )
        started = await _read_sign_in(sessions, deps.store, claim, credential_id)
        if started is None:
            # Revoked meanwhile, or live with a secret the vault no longer holds;
            # `_write` stores a revoked one in no group.
            missing = _failed(
                CatalogUnavailableReason.CREDENTIAL_UNUSABLE,
                ListingCause.SIGNIN_MISSING,
            )
            return _Attempt(credential_id, missing, fingerprint=login)
        result = await _list(
            deps,
            row,
            binary,
            credential_id,
            claim.kind,
            started,
            owner_id=claim.user_id,
        )
        secret_ref = started.secret_ref
        if result.rotated_signin is not None:
            try:
                secret_ref = await _publish(
                    deps, claim, credential_id, started, result.rotated_signin
                )
            except CredentialUnusable:
                # Replaced or revoked meanwhile: the run records nothing, so `_list_one`
                # ends its lease and the next claim retries the group.
                return None
    return _Attempt(credential_id, result, secret_ref=secret_ref, fingerprint=login)


async def _list(
    deps: ListingDeps,
    row: ListingRow,
    binary: Path | None,
    credential_id: UUID,
    kind: CredentialKind,
    started: _Started,
    *,
    owner_id: str,
) -> ListingResult:
    """Run `row`'s listing with the sign-in: the baked CLI, or the API."""
    provider = MODEL_PROVIDERS[row.provider_id]
    if row.kind is ListingKind.MODELS_API:
        if provider.catalog_public:
            return await _list_gateway_account(
                deps.gateway_for(),
                ModelCredentialRef(
                    credential_id=credential_id,
                    owner_id=owner_id,
                    provider=provider.credential_provider,
                    kind=kind,
                    secret_ref=started.secret_ref,
                    health=started.health,
                    source=credential_source_for(kind),
                ),
                started.secret,
            )
        return await list_models_api(
            provider,
            secret=started.secret,
            kind=kind,
            credential_id=credential_id,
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


async def _list_gateway_account(
    gateway: ModelGateway, ref: ModelCredentialRef, secret: str
) -> ListingResult:
    """Fetch the key's list on a claim-local gateway, refusing secret echoes."""
    catalog = await gateway.list_models(ref, FreshnessRequirement.ADMISSION_FRESH)
    if any(contains_secret(model_to_json(model), secret) for model in catalog.models):
        return _failed(CatalogUnavailableReason.INVALID_RESPONSE)
    if catalog.reason is None and not catalog.models:
        return _failed(CatalogUnavailableReason.INVALID_RESPONSE)
    return ListingResult(
        models=catalog.models,
        reason=catalog.reason,
        cause=ListingCause.PROVIDER_REFUSED
        if catalog.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE
        and ref.health in RUNNABLE_HEALTH
        else None,
    )


async def _being_renewed(
    sessions: async_sessionmaker[AsyncSession], credential_id: UUID
) -> bool:
    """Whether a claim on this sign-in's renewal stands. Asked under the refresh lock,
    which a claim is made under too, so none is missed."""
    async with sessions() as session:
        return await renewal_left(session, credential_id) is not None


async def _read_sign_in(
    sessions: async_sessionmaker[AsyncSession],
    store: SecretStore,
    claim: ListingClaim,
    credential_id: UUID,
) -> _Started | None:
    """The live credential's secret and the ref it came from, or None."""
    async with sessions() as session:
        credential = await session.scalar(
            sa.select(UserCredential).where(
                UserCredential.credential_id == credential_id,
                UserCredential.user_id == claim.user_id,
                UserCredential.revoked_at.is_(None),
            )
        )
        if credential is None:
            return None
        try:
            ref, secret = await read_current_secret(session, store, credential)
        except SecretNotFound:
            return None
        if ref != credential.secret_ref:
            await session.refresh(credential)
        return _Started(
            secret=secret, secret_ref=ref, health=credential_health(credential)
        )


async def _publish(
    deps: ListingDeps,
    claim: ListingClaim,
    credential_id: UUID,
    started: _Started,
    blob: str,
) -> str:
    """Publish the sign-in the CLI rotated, retrying a transient failure; returns the
    secret ref now current. A replaced or revoked credential raises at once."""
    for attempt in range(1, PUBLISH_ATTEMPTS + 1):
        try:
            async with deps.sessions() as session, session.begin():
                published = await publish_rotated_sign_in(
                    session,
                    deps.store,
                    credential_id=credential_id,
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
                    credential_id,
                    type(error).__name__,
                )
                return started.secret_ref
            await asyncio.sleep(PUBLISH_RETRY_DELAY_SECONDS * attempt)
    raise AssertionError("unreachable")


def _stored_version(
    claim: ListingClaim, result: ListingResult, attempts: Sequence[_Attempt]
) -> str:
    """The versions key for `result`: `*` if unversioned, else its reported release,
    else another try's reported version, else `claim.version`."""
    listed = listing_row(claim.harness)
    if listed is not None and not listed.per_version:
        return claim.version
    reported = (a.result.reported_version for a in attempts)
    return result.reported_version or next(filter(None, reported), claim.version)


def _failed(
    reason: CatalogUnavailableReason, cause: ListingCause | None = None
) -> ListingResult:
    """A listing that never ran, recorded with why."""
    return ListingResult(reason=reason, cause=cause)


async def _end_lease(session: AsyncSession, claim: ListingClaim) -> None:
    """End the lease of a run that records nothing, as a sign-in it used was replaced or
    revoked; the attempt counts, so after the second no claim retries the group."""
    await renew_listing_lease(session, claim=claim, lease=timedelta(0))


async def _write(
    sessions: async_sessionmaker[AsyncSession],
    claim: ListingClaim,
    result: ListingResult,
    attempts: Sequence[_Attempt],
    found: Sequence[UUID] = (),
) -> None:
    """Record the group's `result` while the sign-in that listed it is live with the
    secret it listed with, locking its row as revoke and replace do; log failures."""
    version = _stored_version(claim, result, attempts)
    lister = next((a for a in attempts if a.result.reason is None), None)
    unusable = CatalogUnavailableReason.CREDENTIAL_UNUSABLE
    async with sessions() as session, session.begin():
        if lister is not None:
            live = sa.select(UserCredential.credential_id).where(
                UserCredential.credential_id == lister.credential_id,
                UserCredential.user_id == claim.user_id,
                UserCredential.revoked_at.is_(None),
                UserCredential.secret_ref == lister.secret_ref,
            )
            if await session.scalar(live.with_for_update(read=True)) is None:
                await _end_lease(session, claim)
                return
        elif attempts:
            shown = next(a for a in attempts if a.result is result)
            live = sa.select(UserCredential.credential_id).where(
                UserCredential.credential_id == shown.credential_id,
                UserCredential.user_id == claim.user_id,
                UserCredential.revoked_at.is_(None),
                UserCredential.fingerprint == shown.fingerprint,
            )
            if await session.scalar(live.with_for_update(read=True)) is None:
                await _end_lease(session, claim)
                return
        elif found:
            live = sa.select(UserCredential.credential_id).where(
                UserCredential.credential_id.in_(found),
                UserCredential.user_id == claim.user_id,
                UserCredential.revoked_at.is_(None),
            )
            if not list(await session.scalars(live.with_for_update(read=True))):
                await _end_lease(session, claim)
                return
        refusals = [
            (a.credential_id, a.fingerprint)
            for a in attempts
            if a.result.reason is unusable
        ]
        refused: list[UUID] = []
        if refusals:
            # A sign-in revoked, or replaced since its try, joins no group's `unusable`;
            # a share lock, as in the lister check, orders the write against a replace.
            refused = list(
                await session.scalars(
                    sa.select(UserCredential.credential_id)
                    .where(
                        sa.tuple_(
                            UserCredential.credential_id, UserCredential.fingerprint
                        ).in_(refusals),
                        UserCredential.revoked_at.is_(None),
                    )
                    .with_for_update(read=True)
                )
            )
        await record_listing(
            session,
            group=claim,
            # A per-release list is named by the binary's version. An
            # unversioned list stays at the requested key, which is `*`.
            version=version,
            models=[model_to_json(model) for model in result.models],
            reason=None if result.reason is None else result.reason.value,
            reported_version=result.reported_version,
            cause=result.cause,
            listed_with=None if lister is None else lister.credential_id,
            refused=refused,
        )
    failures: list[tuple[UUID | None, ListingResult, str | None]] = [
        (a.credential_id, a.result, a.detail) for a in attempts
    ] or [(None, result, None)]
    for credential_id, failed, detail in failures:
        if failed.reason is None:
            continue
        # The line holds ids and our own words, never token, vault or stderr text.
        # Review (2026-11-17), shown invalid: a failure that keeps the group's good
        # list stores only `checked_at`, so this line is its one record of a cause.
        logger.warning(
            "listing failed harness=%s version=%s credential=%s reason=%s cause=%s "
            "exit=%s detail=%s",
            claim.harness,
            _stored_version(claim, failed, attempts),
            credential_id,
            failed.reason.value,
            None if failed.cause is None else failed.cause.value,
            failed.exit_status,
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
