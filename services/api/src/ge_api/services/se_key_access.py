"""One SE key reaching every saved API key on its owner's account, through the gateway.

A saved key reaches LiteLLM on its first call, as a task's key does; each later edit
writes an ask in its own commit, and the worker settles it or stops the SE key.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from pydantic import SecretStr
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import (
    GatewayKeyCredential,
    GatewaySyncAsk,
    SeKeyAccess,
    User,
    UserCredential,
)
from ge_api.db.tables.gateway_routes import GatewayCallWork
from ge_api.db.tables.identity import ApiKey
from ge_api.services.credentials import credential_health
from ge_api.services.identity import can_sign_in
from ge_api.services.worker_wakes import QUEUE_CHANNEL, wait_for_change, worker_wakes
from ge_cli_core.scrubber import scrub as shape_scrub
from ge_core.models.credential import RUNNABLE_HEALTH, CredentialKind
from ge_core.models.saved_key_routes import (
    saved_key_credential_name,
    saved_key_providers,
    saved_key_route,
    se_key_bearer,
)
from ge_core.ports.gateway_route import GatewayRouteLifecycle
from ge_core.ports.secrets import SecretStore

__all__ = [
    "SYNC_RECONCILE_SUBJECT",
    "SYNC_SUBJECT",
    "drain_asks_by_subject",
    "drain_sync_asks",
    "grant_se_key",
    "hold_on_first_use",
    "run_gateway_sync",
    "se_key_reaches_models",
    "se_key_reaches_models_expr",
    "se_key_works_expr",
    "settle_ask",
    "settle_record_switch",
    "settle_saved_key",
    "stop_se_key",
    "wake_for_waiting_syncs",
]

logger = logging.getLogger(__name__)

#: The worker wake each ask's trigger sends (migration `c4f19a7e2d60`).
SYNC_SUBJECT = "queue:gateway-sync"
#: The reconcile's own notice: a failed pass's backoff ignores asks and ends on this.
SYNC_RECONCILE_SUBJECT = "queue:gateway-sync-reconcile"
#: Writes one settle makes while edits keep landing; each later edit has its own ask.
SETTLE_ROUNDS = 3
#: A failed pass's first retry waits this long, doubling while it keeps failing.
FIRST_BACKOFF_SECONDS = 1.0


def _log_pending(what: str, exc: Exception) -> None:
    """Record a change left for its retry, with its cause scrubbed."""
    logger.warning(
        "gateway sync for %s still pending: %s",
        what,
        shape_scrub(f"{type(exc).__name__}: {exc}")[:300],
    )


def se_key_works_expr(now: datetime) -> sa.ColumnElement[bool]:
    """SQL predicate: SE key is unrevoked, unexpired, and its owner can sign in."""
    return sa.and_(
        ApiKey.revoked_at.is_(None),
        sa.or_(ApiKey.expires_at.is_(None), ApiKey.expires_at > now),
        can_sign_in(),
    )


def se_key_reaches_models_expr(now: datetime) -> sa.ColumnElement[bool]:
    """SQL predicate: confirmed minted, not released, and key and owner still work."""
    return sa.func.coalesce(
        sa.and_(
            SeKeyAccess.minted_at.is_not(None),
            SeKeyAccess.released_at.is_(None),
            se_key_works_expr(now),
        ),
        sa.false(),
    )


async def se_key_reaches_models(session: AsyncSession, prefix: str) -> bool:
    """Whether *prefix* currently satisfies `se_key_reaches_models_expr`."""
    now = datetime.now(UTC)
    reaches = await session.scalar(
        sa.select(se_key_reaches_models_expr(now))
        .select_from(ApiKey)
        .join(User, User.user_id == ApiKey.user_id)
        .outerjoin(SeKeyAccess, SeKeyAccess.prefix == ApiKey.prefix)
        .where(ApiKey.prefix == prefix)
    )
    return bool(reaches)


async def _still_works(session: AsyncSession, prefix: str) -> bool:
    """Whether this SE key's owner can sign in and the key is live and unexpired."""
    now = datetime.now(UTC)
    works = await session.scalar(
        sa.select(sa.literal(True))
        .select_from(ApiKey)
        .join(User, User.user_id == ApiKey.user_id)
        .where(ApiKey.prefix == prefix, se_key_works_expr(now))
    )
    return bool(works)


async def stop_se_key(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle,
    prefix: str,
    gateway_id: str | None,
) -> None:
    """Release an SE key's row, commit, then revoke its LiteLLM key by alias on every
    ask once it stops working or was released; a deleted row uses its ask's gateway."""
    access = await session.get(SeKeyAccess, prefix, populate_existing=True)
    if access is not None:
        # A mint can land after the stop that released the row, and nothing mints a
        # released key again, so only an unreleased key that still works is kept.
        if access.released_at is None and await _still_works(session, prefix):
            return
        gateway_id = access.gateway_id
        # Released before the lookup (review 2026-11-21), so a mint that lands during
        # it finds the row released and the grant asks for another stop.
        access.released_at = datetime.now(UTC)
        await session.commit()
    # A gateway dropped from the retired list has no client here, so only shutting that
    # gateway down stops its keys; an unreleased row would retry an ask nothing serves.
    if gateway_id is not None and gateway_id in lifecycle.gateway_ids:
        await lifecycle.revoke_se_key(prefix, gateway_id=gateway_id)


async def grant_se_key(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle | None,
    *,
    prefix: str,
    user_id: str,
    key: str,
    expires_in_days: int | None,
    byok_enabled: bool,
) -> bool:
    """Mint a just-issued SE key's LiteLLM key while its text exists; True only if the
    key then reaches models; an unseen LiteLLM key is still revoked with the SE key."""
    if lifecycle is None or not byok_enabled:
        return False
    # The row commits before the mint, so a key whose answer was lost is on record.
    session.add(
        SeKeyAccess(prefix=prefix, user_id=user_id, gateway_id=lifecycle.gateway_id)
    )
    try:
        await session.commit()
    except Exception as exc:  # noqa: BLE001 -- nothing was minted; the key works for the API
        _log_pending(prefix, exc)
        await session.rollback()
        return False
    bearer = se_key_bearer(key)
    try:
        await lifecycle.mint_se_key(
            prefix=prefix,
            bearer=bearer,
            user_id=user_id,
            # The mint runs in the request that issued the key (review 2026-11-10), so
            # LiteLLM's whole-day duration ends seconds after the key's own expiry.
            days=expires_in_days,
        )
        minted = True
    except Exception as exc:  # noqa: BLE001 -- the key still works for the API
        _log_pending(prefix, exc)
        minted = False
    # A revoke during the mint may be settled before the key exists, so ask again.
    try:
        # The row is read after the works check (review 2026-11-21), so a stop that
        # commits while that check runs shows here as a release.
        works = await _still_works(session, prefix)
        access = await session.get(SeKeyAccess, prefix, populate_existing=True)
        still_works = access is not None and works
        # The row committed unreleased, so a release now means a stop ran mid-mint and
        # may have revoked before the key existed; the stop revokes a released row.
        stopped_meanwhile = access is not None and access.released_at is not None
        # Such a key stays unconfirmed and its owner issues another (review 2026-11-21);
        # minting it again would undo the stop that released it.
        # A key deleted meanwhile took its row with it; its stop may predate the mint.
        # The row stays released (review 2026-11-21): reopened, a stop after the owner's
        # reactivation would keep the key a lost mint made.
        # A failed mint asks a stop: its key may exist, and a release still committing
        # is unseen; with no stop, the ask leaves the key blocked (review 2026-11-21).
        # Review note: that key stays blocked on purpose. It makes no call, so no
        # recorded call confirms it; its owner, told it reaches no models, issues
        # another, and the stop deletes it once the SE key stops working.
        if not minted or not still_works or stopped_meanwhile:
            session.add(
                GatewaySyncAsk(
                    kind="se_key", subject=prefix, gateway_id=lifecycle.gateway_id
                )
            )
        elif access is not None:
            # The read ends here, so the unblock's call holds no pooled connection,
            # and the grant unblocks only a confirmed key (review 2026-11-21).
            await session.commit()
            # Review note: a failed or cancelled unblock is not retried and reports no
            # models, since the grant cannot tell if LiteLLM applied it. Replacing the
            # key always works, while reporting true could hide a still-blocked key; an
            # applied one serves its owner, and its first recorded call confirms it.
            await lifecycle.unblock_se_key(bearer=bearer)
            access.minted_at = datetime.now(UTC)
        await session.flush()
        reaches = await se_key_reaches_models(session, prefix)
        await session.commit()
    except Exception as exc:  # noqa: BLE001 -- the key is issued; only models are off
        _log_pending(prefix, exc)
        await session.rollback()
        # Unchecked, a revoke during the mint may have gone unseen: fail closed.
        # Review note: no ask is written if this revoke fails; its stop would keep an
        # unreleased key that still works, and stops it once the key stops working.
        with suppress(Exception):
            await lifecycle.revoke_se_key(prefix, gateway_id=lifecycle.gateway_id)
        return False
    return reaches


def _saved_key_state(credential: UserCredential) -> tuple[str, str, bool]:
    """What the gateway should hold for a saved key: its name, its value's
    fingerprint, and whether it is revoked."""
    return credential.label, credential.fingerprint, credential.revoked_at is not None


class _SavedKeyWritePending(Exception):
    """First use must wait for another attempt or worker cleanup."""


async def _finish_first_use(session: AsyncSession, ask_id: int) -> None:
    """Commit any replacement sync with removal of the completed write."""
    await session.execute(
        sa.delete(GatewaySyncAsk).where(GatewaySyncAsk.ask_id == ask_id)
    )
    await session.commit()


async def _retire_first_use(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle,
    credential: UserCredential,
    name: str,
    ask_id: int,
) -> None:
    """Keep the original write for retry if cleanup fails after a concurrent drain."""
    try:
        replacement_queued = await _retire_written_name(
            session,
            lifecycle,
            credential,
            name,
            lifecycle.gateway_id,
            queue_replacement=True,
            first_use=True,
        )
    except Exception as exc:
        _log_pending(f"saved-key write {ask_id}", exc)
        # The worker can already have deleted this settled ask.
        if (
            await session.scalar(
                sa.select(GatewaySyncAsk.ask_id).where(GatewaySyncAsk.ask_id == ask_id)
            )
            is None
        ):
            session.add(
                GatewaySyncAsk(
                    kind="saved_key_write",
                    subject=str(credential.credential_id),
                    gateway_id=lifecycle.gateway_id,
                    saved_key_name=name,
                    hold_deadline_at=sa.func.clock_timestamp(),
                    write_settled_at=datetime.now(UTC),
                )
            )
        await session.commit()
        raise _SavedKeyWritePending from None
    if replacement_queued:
        await _finish_first_use(session, ask_id)
        raise _SavedKeyWritePending


async def _hold_first_use(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle,
    credential: UserCredential,
    name: str,
    hold: Callable[..., Awaitable[None]],
) -> int:
    """Commit the write before I/O and fit the hold inside its database deadline."""
    gateway_id = lifecycle.gateway_id
    timeout = lifecycle.saved_key_write_timeout(gateway_id)
    ask = GatewaySyncAsk(
        kind="saved_key_write",
        subject=str(credential.credential_id),
        gateway_id=gateway_id,
        saved_key_name=name,
        hold_deadline_at=sa.func.clock_timestamp() + timedelta(seconds=timeout),
    )
    session.add(ask)
    await session.flush()
    ask_id = ask.ask_id
    await session.commit()
    loop = asyncio.get_running_loop()
    before_read = loop.time()
    remaining = await session.scalar(
        sa.select(
            sa.extract(
                "epoch", GatewaySyncAsk.hold_deadline_at - sa.func.clock_timestamp()
            )
        ).where(GatewaySyncAsk.ask_id == ask_id)
    )
    await session.commit()
    deadline = before_read + float(remaining or 0)
    if loop.time() >= deadline:
        raise _SavedKeyWritePending

    try:
        async with asyncio.timeout_at(deadline):
            await hold(gateway_id=gateway_id)
    except Exception as exc:
        # A lost reply can hide an overwrite of a newer value under the same
        # name. The named cleanup leaves live names alone, so sync the value too.
        session.add(GatewaySyncAsk(kind="saved_key", subject=ask.subject))
        error: Exception | None = exc
    else:
        error = None
    await session.execute(
        sa.update(GatewaySyncAsk)
        .where(GatewaySyncAsk.ask_id == ask_id)
        .values(write_settled_at=datetime.now(UTC))
    )
    await session.commit()
    if error is not None:
        await _retire_first_use(session, lifecycle, credential, name, ask_id)
        await session.commit()
        raise error
    return ask_id


async def _apply(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle,
    store: SecretStore,
    credential: UserCredential,
    held: GatewayKeyCredential,
    wrote: str | None,
    *,
    all_gateways: bool = False,
    first_use: bool = False,
) -> int | None:
    """Record the name before the key lands so a later settle can blank it.
    Return the ask ID for a first-use hold that needs a reread."""
    name, fingerprint, revoked = _saved_key_state(credential)
    owner = credential.user_id
    old = held.synced_name
    # Another settle may record a newer name before this one's last write lands, so
    # this settle blanks the name it wrote last round unless that is still the name.
    stale = {each for each in (old, wrote) if each is not None and each != name}
    registered_at = held.registered_at
    now = datetime.now(UTC)
    route = saved_key_route(credential.credential_id, credential.provider)
    gateways = _gateways(lifecycle) if all_gateways else (lifecycle.gateway_id,)

    async def retire(names: set[str]) -> None:
        """Blank each name on every target before reporting the first failure."""
        first: Exception | None = None
        for each in sorted(names):
            error = await _fan_out(
                gateways,
                partial(
                    lifecycle.retire_saved_key, saved_key_credential_name(owner, each)
                ),
            )
            if first is None:
                first = error
        if first is not None:
            raise first

    if revoked or route is None:
        # A key saved since under this name is held again on its next call. Skipping the
        # blank because another live key has the name would keep this revoked value
        # serving it: the hook asks the API only about a blank or missing credential.
        if first_use:
            return None
        await retire(stale | {name})
        held.retired_at = now
        return None
    secret_ref = credential.secret_ref
    # A key saved since under an old name is held again on its next call.
    if not first_use:
        await retire(stale)
    if not first_use and old != name:
        held.synced_name = name
        await session.commit()
    secret = await store.get(secret_ref)
    credential_name = saved_key_credential_name(owner, name)
    hold = partial(lifecycle.hold_saved_key, credential_name, route, SecretStr(secret))
    ask_id = None
    if first_use:
        ask_id = await _hold_first_use(session, lifecycle, credential, name, hold)
    else:
        error = await _fan_out(gateways, hold)
        if error is not None:
            # A lost reply can leave an obsolete value. No lock orders a write
            # LiteLLM applies after a timeout (review 2026-11-10).
            with suppress(Exception):
                await retire({name})
            raise error
    held.synced_fingerprint = fingerprint
    held.gateway_id = lifecycle.gateway_id
    held.registered_at = registered_at or now
    held.retired_at = None
    return ask_id


async def settle_saved_key(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle,
    store: SecretStore,
    credential_id: UUID,
    *,
    byok_enabled: bool,
    all_gateways: bool = False,
    first_use: bool = False,
) -> bool:
    """Bring LiteLLM to this saved key's state with no lock: write it, re-read, and
    write again while it moved; False when it kept moving, left to its newer asks."""
    applied: tuple[str, str, bool] | None = None
    for _ in range(SETTLE_ROUNDS):
        credential = await session.get(
            UserCredential, credential_id, populate_existing=True
        )
        held = await session.get(
            GatewayKeyCredential, credential_id, populate_existing=True
        )
        # An unheld key has not left the vault; first use writes only on live.
        if (
            credential is None
            or held is None
            or (not all_gateways and held.gateway_id != lifecycle.gateway_id)
        ):
            return True
        if first_use and held.synced_name != credential.label:
            session.add(GatewaySyncAsk(kind="saved_key", subject=str(credential_id)))
            await session.commit()
            return False
        state = _saved_key_state(credential)
        # With own-key routing off only a revoke reaches the gateway.
        if state == applied or (not byok_enabled and not state[2]):
            return True
        wrote = applied[0] if applied is not None else None
        ask_id = await _apply(
            session,
            lifecycle,
            store,
            credential,
            held,
            wrote,
            all_gateways=all_gateways,
            first_use=first_use,
        )
        await session.commit()
        if ask_id is not None:
            current = await session.get(
                UserCredential, credential_id, populate_existing=True
            )
            if current is not None and (
                current.label != state[0] or current.revoked_at is not None
            ):
                await _retire_first_use(session, lifecycle, current, state[0], ask_id)
            await _finish_first_use(session, ask_id)
        applied = state
        last = saved_key_credential_name(credential.user_id, state[0])
    # Edits kept landing, so the last write may have landed after a newer settle that
    # nothing re-reads; it is left blank for the next call to ask the API.
    with suppress(Exception):
        gateways = _gateways(lifecycle) if all_gateways else (lifecycle.gateway_id,)
        await _fan_out(gateways, partial(lifecycle.retire_saved_key, last))
    return False


async def _live_saved_key(
    session: AsyncSession, user_id: str, name: str
) -> UserCredential | None:
    """The owner's saved API key named *name* while a run could use it (live and
    unexpired) and the owner can sign in."""
    credential = await session.scalar(
        sa.select(UserCredential)
        .join(User, User.user_id == UserCredential.user_id)
        .where(
            UserCredential.user_id == user_id,
            UserCredential.label == name,
            UserCredential.kind == CredentialKind.API_KEY,
            UserCredential.provider.in_(saved_key_providers()),
            UserCredential.revoked_at.is_(None),
            can_sign_in(),
        )
    )
    if credential is None or credential_health(credential) not in RUNNABLE_HEALTH:
        return None
    return credential


async def hold_on_first_use(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle,
    store: SecretStore,
    *,
    user_id: str,
    name: str,
) -> bool | None:
    """Copy this saved key from the vault into LiteLLM, as a task does on first use;
    False when the owner has no live saved key, None when the worker must settle it."""
    credential = await _live_saved_key(session, user_id, name)
    if credential is None:
        await session.commit()
        return False
    # The row commits first, so an edit committing from here on asks the worker too.
    await session.execute(
        insert(GatewayKeyCredential)
        .values(
            credential_id=credential.credential_id,
            gateway_id=lifecycle.gateway_id,
            synced_fingerprint=credential.fingerprint,
        )
        .on_conflict_do_update(
            index_elements=[GatewayKeyCredential.credential_id],
            set_={"gateway_id": lifecycle.gateway_id},
        )
    )
    await session.execute(
        sa.update(GatewayKeyCredential)
        .where(
            GatewayKeyCredential.credential_id == credential.credential_id,
            GatewayKeyCredential.synced_name.is_(None),
        )
        .values(synced_name=name)
    )
    await session.commit()
    try:
        settled = await settle_saved_key(
            session,
            lifecycle,
            store,
            credential.credential_id,
            byok_enabled=True,
            first_use=True,
        )
    except _SavedKeyWritePending:
        return None
    return True if settled else None


def _gateways(lifecycle: GatewayRouteLifecycle) -> tuple[str, ...]:
    """Every reachable gateway, the live one first, then retired ones by URL."""
    live = lifecycle.gateway_id
    return (
        live,
        *(gateway for gateway in sorted(lifecycle.gateway_ids) if gateway != live),
    )


async def _fan_out(
    gateways: tuple[str, ...], write: Callable[..., Awaitable[None]]
) -> Exception | None:
    """Call *write* on every gateway; return the first error after all attempts."""
    first: Exception | None = None
    for gateway_id in gateways:
        try:
            await write(gateway_id=gateway_id)
        except Exception as exc:
            if first is None:
                first = exc
    return first


async def settle_record_switch(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle,
    user_id: str,
    *,
    all_gateways: bool = True,
) -> None:
    """Write *user_id*'s switch to every reachable gateway, live first when asked,
    re-reading after each write; raises while it keeps moving, so its asks stay."""
    applied: bool | None = None
    for _ in range(SETTLE_ROUNDS):
        on = bool(
            await session.scalar(
                sa.select(User.record_gateway_calls).where(User.user_id == user_id)
            )
        )
        if on == applied:
            return
        gateways = _gateways(lifecycle) if all_gateways else (lifecycle.gateway_id,)
        error = await _fan_out(
            gateways, partial(lifecycle.set_record_switch, user_id, on=on)
        )
        if error is not None:
            raise error
        # Ends the read's transaction, so the re-read sees a settle landed meanwhile.
        await session.commit()
        applied = on
    raise RuntimeError(f"call-record switch for {user_id} kept changing; retried")


async def settle_ask(
    sessions: async_sessionmaker[AsyncSession],
    row: Any,
    ids: Any,
    settle: Callable[[AsyncSession, Any], Awaitable[None]],
    pending: Callable[[Any, Exception], None],
) -> bool:
    """Settle one grouped ask in its own session and delete its ids; True on error."""
    try:
        async with sessions() as session:
            await settle(session, row)
            await session.execute(
                sa.delete(ids.class_).where(
                    ids == sa.any_(sa.literal(row[-1], sa.ARRAY(sa.BigInteger)))
                )
            )
            await session.commit()
    except Exception as exc:  # noqa: BLE001 -- one subject must not hold up the rest
        pending(row, exc)
        return True
    return False


async def drain_asks_by_subject(
    sessions: async_sessionmaker[AsyncSession],
    asked: Any,
    ids: Any,
    settle: Callable[[AsyncSession, Any], Awaitable[None]],
    pending: Callable[[Any, Exception], None],
) -> tuple[bool, bool]:
    """Settle each subject *asked* groups (ask ids last) in its own session, deleting
    those ids only after it succeeds; returns whether any was asked and any failed."""
    async with sessions() as session:
        rows = (await session.execute(asked)).all()
    failed = False
    for row in rows:
        if await settle_ask(sessions, row, ids, settle, pending):
            failed = True
    return bool(rows), failed


async def _settle_saved_key_write(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle,
    ask: Any,
) -> bool:
    """Retire a superseded first-use name; return whether its ask can be deleted."""
    credential = await session.get(
        UserCredential, UUID(ask.subject), populate_existing=True
    )
    if credential is None:
        return True
    done = ask.write_settled_at is not None or ask.deadline_elapsed
    if credential.label == ask.saved_key_name and credential.revoked_at is None:
        return bool(done)
    await _retire_written_name(
        session,
        lifecycle,
        credential,
        ask.saved_key_name,
        ask.gateway_id,
        queue_replacement=bool(done),
    )
    return bool(done)


async def _retire_written_name(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle,
    credential: UserCredential,
    name: str,
    gateway_id: str,
    *,
    queue_replacement: bool,
    first_use: bool = False,
) -> bool:
    """Return whether a replacement sync was queued. Historical asks spare a
    registered replacement, but a first use may just have overwritten it."""
    replacement = await _live_saved_key(session, credential.user_id, name)
    replacement_held = (
        await session.get(GatewayKeyCredential, replacement.credential_id)
        if replacement is not None
        and replacement.credential_id != credential.credential_id
        else None
    )
    registered = (
        replacement_held is not None
        and replacement_held.gateway_id == gateway_id
        and replacement_held.synced_name == name
        and replacement_held.registered_at is not None
        and replacement_held.retired_at is None
    )
    if registered and queue_replacement and replacement is not None:
        session.add(
            GatewaySyncAsk(kind="saved_key", subject=str(replacement.credential_id))
        )
    if first_use or not registered:
        await lifecycle.retire_saved_key(
            saved_key_credential_name(credential.user_id, name),
            gateway_id=gateway_id,
        )
    return registered and queue_replacement


async def _drain_saved_key_writes(
    sessions: async_sessionmaker[AsyncSession],
    lifecycle: GatewayRouteLifecycle,
) -> tuple[bool, bool]:
    """Process first-use asks separately and delete only confirmed obligations."""
    async with sessions() as session:
        rows = (
            await session.execute(
                sa.select(
                    GatewaySyncAsk.ask_id,
                    GatewaySyncAsk.subject,
                    GatewaySyncAsk.gateway_id,
                    GatewaySyncAsk.saved_key_name,
                    GatewaySyncAsk.write_settled_at,
                    (GatewaySyncAsk.hold_deadline_at < sa.func.now()).label(
                        "deadline_elapsed"
                    ),
                ).where(GatewaySyncAsk.kind == "saved_key_write")
            )
        ).all()
    worked = failed = False
    for row in rows:
        try:
            async with sessions() as session:
                done = await _settle_saved_key_write(session, lifecycle, row)
                if done:
                    await session.execute(
                        sa.delete(GatewaySyncAsk).where(
                            GatewaySyncAsk.ask_id == row.ask_id
                        )
                    )
                    await session.commit()
                    worked = True
                else:
                    await session.commit()
        except Exception as exc:  # noqa: BLE001 -- another gateway can still settle
            _log_pending(f"saved-key write {row.ask_id}", exc)
            failed = True
    return worked, failed


async def drain_sync_asks(
    sessions: async_sessionmaker[AsyncSession],
    lifecycle: GatewayRouteLifecycle,
    store: SecretStore,
    *,
    byok_enabled: bool,
) -> tuple[bool, bool]:
    """Settle every asked subject once, deleting the asks read before it; returns
    whether any was asked and whether one failed, whose asks stay for the retry."""

    async def settle(session: AsyncSession, row: Any) -> None:
        """Run the settle the ask's kind names for its subject."""
        kind, subject, gateway_id, _ask_ids = row
        if kind == "saved_key":
            await settle_saved_key(
                session,
                lifecycle,
                store,
                UUID(subject),
                byok_enabled=byok_enabled,
                all_gateways=True,
            )
        elif kind == "record_switch":
            await settle_record_switch(session, lifecycle, subject)
        else:
            await stop_se_key(session, lifecycle, subject, gateway_id)

    worked, failed = await drain_asks_by_subject(
        sessions,
        sa.select(
            GatewaySyncAsk.kind,
            GatewaySyncAsk.subject,
            sa.func.max(GatewaySyncAsk.gateway_id),
            sa.func.array_agg(GatewaySyncAsk.ask_id),
        )
        .where(GatewaySyncAsk.kind.in_(("saved_key", "record_switch", "se_key")))
        .group_by(GatewaySyncAsk.kind, GatewaySyncAsk.subject),
        GatewaySyncAsk.ask_id,
        settle,
        lambda row, exc: _log_pending(f"{row[0]} {row[1]}", exc),
    )
    write_worked, write_failed = await _drain_saved_key_writes(sessions, lifecycle)
    return worked or write_worked, failed or write_failed


async def wake_for_waiting_syncs(sessions: async_sessionmaker[AsyncSession]) -> bool:
    """The reconcile's gateway-sync wake step: send its own notice when any ask waits,
    so asks a failing pass left drain within one reconcile period."""
    async with sessions() as session, session.begin():
        waiting = sa.or_(
            sa.exists().select_from(GatewaySyncAsk),
            sa.exists().select_from(GatewayCallWork),
        )
        if not await session.scalar(sa.select(waiting)):
            return False
        await session.execute(
            sa.select(sa.func.pg_notify(QUEUE_CHANNEL, SYNC_RECONCILE_SUBJECT))
        )
    return True


async def run_gateway_sync(
    sessions: async_sessionmaker[AsyncSession],
    lifecycle: GatewayRouteLifecycle,
    store: SecretStore,
    stop: asyncio.Event,
    *,
    byok_enabled: bool,
) -> None:
    """Serve each ask as it commits, draining asks left at start or after a reconnect;
    a failed pass backs off until the reconcile's notice."""
    # An ask notice cannot end a failure's backoff, or each settings flip would make a
    # management write while the gateway fails; only the reconcile's notice does.
    backoff = FIRST_BACKOFF_SECONDS
    with (
        worker_wakes.subscription([SYNC_SUBJECT, SYNC_RECONCILE_SUBJECT]) as changed,
        worker_wakes.subscription([SYNC_RECONCILE_SUBJECT]) as reconciled,
    ):
        while not stop.is_set():
            changed.clear()
            reconciled.clear()
            rest = None
            if worker_wakes.available:
                try:
                    worked, failed = await drain_sync_asks(
                        sessions, lifecycle, store, byok_enabled=byok_enabled
                    )
                    if failed:
                        rest, backoff = backoff, backoff * 2
                    else:
                        backoff = FIRST_BACKOFF_SECONDS
                        if worked:
                            continue
                except Exception as exc:  # noqa: BLE001 -- retry a failed database operation
                    _log_pending("the queue", exc)
                    rest, backoff = backoff, backoff * 2
            # polling-allowed: retry gateway sync only after a failed pass's backoff
            await wait_for_change(changed if rest is None else reconciled, stop, rest)
