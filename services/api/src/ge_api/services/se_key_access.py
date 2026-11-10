"""One SE key reaching every saved API key on its owner's account, through the gateway.

A saved key is one named credential, an SE key one LiteLLM key allowed its own scope,
and each pair two catch-all entries; `_converge` brings the gateway to a user's state.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import sqlalchemy as sa
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import GatewayKeyCredential, SeKeyAccess, User, UserCredential
from ge_api.db.tables.identity import ApiKey
from ge_api.services.identity import can_sign_in
from ge_core.models.credential import CredentialKind
from ge_core.models.saved_key_routes import (
    SavedKeyRoute,
    saved_key_providers,
    saved_key_route,
    se_key_bearer,
    se_key_scope,
)
from ge_core.ports.gateway_route import GatewayRouteLifecycle
from ge_core.ports.secrets import SecretStore
from ge_core.scrubber import scrub as shape_scrub

__all__ = ["grant_se_key", "sweep_se_key_access", "sync_saved_keys"]

logger = logging.getLogger(__name__)


def _log_pending(what: str, exc: Exception) -> None:
    """Record a repair left for the next pass, with its cause scrubbed."""
    logger.warning(
        "SE key access for %s still pending: %s",
        what,
        shape_scrub(f"{type(exc).__name__}: {exc}")[:300],
    )


async def _lock_user(session: AsyncSession, user_id: str) -> None:
    """Run one user's syncs one at a time, each seeing what the last one committed."""
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": f"ge:se-key-access:{user_id}"},
    )


async def _accesses(
    session: AsyncSession, user_id: str, now: datetime
) -> tuple[list[SeKeyAccess], list[SeKeyAccess]]:
    """This user's unreleased SE keys, as (still works, no longer works)."""
    owner_can_sign_in = await session.scalar(
        sa.select(can_sign_in()).where(User.user_id == user_id)
    )
    rows = await session.execute(
        sa.select(SeKeyAccess, ApiKey)
        .join(ApiKey, ApiKey.prefix == SeKeyAccess.prefix)
        .where(SeKeyAccess.user_id == user_id, SeKeyAccess.released_at.is_(None))
        .order_by(SeKeyAccess.prefix)
        .execution_options(populate_existing=True)
    )
    live: list[SeKeyAccess] = []
    dead: list[SeKeyAccess] = []
    for access, key in rows:
        works = (
            owner_can_sign_in
            and key.revoked_at is None
            and (key.expires_at is None or key.expires_at > now)
        )
        (live if works else dead).append(access)
    return live, dead


async def _saved_keys(
    session: AsyncSession, user_id: str
) -> list[tuple[UserCredential, GatewayKeyCredential | None, SavedKeyRoute]]:
    """Saved API keys the gateway has or should have, each with its sync row."""
    rows = await session.execute(
        sa.select(UserCredential, GatewayKeyCredential)
        .outerjoin(
            GatewayKeyCredential,
            GatewayKeyCredential.credential_id == UserCredential.credential_id,
        )
        .where(
            UserCredential.user_id == user_id,
            UserCredential.kind == CredentialKind.API_KEY,
            UserCredential.provider.in_(saved_key_providers()),
            sa.or_(
                UserCredential.revoked_at.is_(None),
                sa.and_(
                    GatewayKeyCredential.credential_id.is_not(None),
                    GatewayKeyCredential.retired_at.is_(None),
                ),
            ),
        )
        .order_by(UserCredential.created_at, UserCredential.credential_id)
        .execution_options(populate_existing=True)
    )
    return [
        (credential, held, route)
        for credential, held in rows
        if (route := saved_key_route(credential.credential_id, credential.provider))
        is not None
    ]


async def _release(
    lifecycle: GatewayRouteLifecycle,
    access: SeKeyAccess,
    saved: list[tuple[UserCredential, GatewayKeyCredential | None, SavedKeyRoute]],
    now: datetime,
) -> None:
    """Stop an SE key, then remove its entries, so it fails at once."""
    if access.gateway_id in lifecycle.gateway_ids:
        await lifecycle.revoke_gateway_key(
            access.token_id, gateway_id=access.gateway_id
        )
    if access.gateway_id == lifecycle.gateway_id:
        for _, held, route in saved:
            if held is not None and held.synced_name is not None:
                await lifecycle.close_saved_key(route, access.scope, held.synced_name)
    access.released_at = now


async def _retire(
    lifecycle: GatewayRouteLifecycle,
    held: GatewayKeyCredential,
    route: SavedKeyRoute,
    live: list[SeKeyAccess],
    now: datetime,
) -> None:
    """Blank a revoked saved key first, so it stops at once, then remove its entries."""
    await lifecycle.retire_saved_key(route)
    if held.synced_name is not None:
        for access in live:
            await lifecycle.close_saved_key(route, access.scope, held.synced_name)
    held.retired_at = now


async def _sync_saved_key(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle,
    store: SecretStore,
    credential: UserCredential,
    held: GatewayKeyCredential | None,
    route: SavedKeyRoute,
    live: list[SeKeyAccess],
    now: datetime,
) -> None:
    """Bring the gateway to this saved key's state; rows change only on success."""
    if credential.revoked_at is not None:
        if held is not None:
            await _retire(lifecycle, held, route, live, now)
        return
    if held is None:
        if not live:
            return
        held = GatewayKeyCredential(
            credential_id=credential.credential_id,
            gateway_id=lifecycle.gateway_id,
            synced_fingerprint=credential.fingerprint,
        )
        session.add(held)
        await session.flush()
    first_time = held.registered_at is None
    if (
        first_time
        or held.synced_fingerprint != credential.fingerprint
        or held.gateway_id != lifecycle.gateway_id
    ):
        secret = await store.get(credential.secret_ref)
        await lifecycle.hold_saved_key(route, SecretStr(secret))
        held.synced_fingerprint = credential.fingerprint
        held.gateway_id = lifecycle.gateway_id
    old_name = held.synced_name if held.synced_name != credential.label else None
    if old_name is not None:
        for access in live:
            await lifecycle.close_saved_key(route, access.scope, old_name)
    new_keys = [access for access in live if access.registered_at is None]
    for access in live if first_time or old_name is not None else new_keys:
        await lifecycle.open_saved_key(route, access.scope, credential.label)
    held.synced_name = credential.label
    held.registered_at = held.registered_at or now


async def _converge(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle,
    store: SecretStore,
    user_id: str,
    *,
    byok_enabled: bool,
) -> None:
    """Bring the gateway to this user's state; every gateway call is safe to repeat, so
    a failure leaves its row unfinished and the next pass does it again."""
    await _lock_user(session, user_id)
    now = datetime.now(UTC)
    working, dead = await _accesses(session, user_id, now)
    saved = await _saved_keys(session, user_id)
    for access in dead:
        try:
            await _release(lifecycle, access, saved, now)
        except Exception as exc:  # noqa: BLE001 -- retried next pass; never blocks the rest
            _log_pending(access.prefix, exc)
    live = [row for row in working if row.gateway_id == lifecycle.gateway_id]
    settled = byok_enabled
    for credential, held, route in saved:
        # With own-key routing off only cleanup runs: nothing new reaches the gateway.
        if not byok_enabled and credential.revoked_at is None:
            continue
        try:
            await _sync_saved_key(
                session, lifecycle, store, credential, held, route, live, now
            )
        except Exception as exc:  # noqa: BLE001 -- retried next pass; never blocks the rest
            settled = False
            _log_pending(str(credential.credential_id), exc)
    if settled:
        for access in live:
            access.registered_at = access.registered_at or now
    await session.flush()


async def sync_saved_keys(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle | None,
    store: SecretStore,
    user_id: str,
    *,
    byok_enabled: bool,
) -> None:
    """Send a committed edit to the gateway now; a failure is left to the sweep,
    so the request still succeeds."""
    if lifecycle is None:
        return
    try:
        await _converge(session, lifecycle, store, user_id, byok_enabled=byok_enabled)
        await session.commit()
    except Exception as exc:  # noqa: BLE001 -- the sweep retries; the edit is already saved
        _log_pending(user_id, exc)
        await session.rollback()


async def grant_se_key(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle | None,
    store: SecretStore,
    *,
    prefix: str,
    user_id: str,
    key: str,
    expires_in_days: int | None,
    byok_enabled: bool,
) -> bool:
    """Set up a just-issued SE key while its text exists; False leaves it API-only.

    Its row commits before the sync so a saved key added meanwhile cannot miss it."""
    if lifecycle is None or not byok_enabled:
        return False
    try:
        token_id = await lifecycle.mint_se_key(
            scope=se_key_scope(key),
            bearer=se_key_bearer(key),
            user_id=user_id,
            days=expires_in_days,
        )
    except Exception as exc:  # noqa: BLE001 -- the key still works for the API
        _log_pending(prefix, exc)
        return False
    session.add(
        SeKeyAccess(
            prefix=prefix,
            user_id=user_id,
            scope=se_key_scope(key),
            gateway_id=lifecycle.gateway_id,
            token_id=token_id,
        )
    )
    try:
        await session.commit()
    except Exception as exc:  # noqa: BLE001 -- an unrecorded LiteLLM key must not stay live
        _log_pending(prefix, exc)
        await session.rollback()
        await lifecycle.revoke_gateway_key(token_id, gateway_id=lifecycle.gateway_id)
        return False
    await sync_saved_keys(session, lifecycle, store, user_id, byok_enabled=True)
    return True


def _users_to_repair(
    gateway_id: str, now: datetime, *, byok_enabled: bool
) -> sa.Select[tuple[str]]:
    """Users whose SE key or saved key differs from what the gateway holds;
    with own-key routing off, only those with something to stop."""
    open_access = SeKeyAccess.released_at.is_(None)
    dead = (
        sa.select(SeKeyAccess.user_id)
        .join(ApiKey, ApiKey.prefix == SeKeyAccess.prefix)
        .join(User, User.user_id == SeKeyAccess.user_id)
        .where(
            open_access,
            sa.or_(
                ApiKey.revoked_at.is_not(None),
                ApiKey.expires_at <= now,
                ~can_sign_in(),
            ),
        )
    )
    unfinished = sa.select(SeKeyAccess.user_id).where(
        open_access,
        SeKeyAccess.gateway_id == gateway_id,
        SeKeyAccess.registered_at.is_(None),
    )
    has_access = sa.exists().where(
        SeKeyAccess.user_id == UserCredential.user_id,
        open_access,
        SeKeyAccess.gateway_id == gateway_id,
    )
    is_held = GatewayKeyCredential.credential_id.is_not(None)
    is_live = UserCredential.revoked_at.is_(None)
    stale = sa.and_(~is_live, is_held, GatewayKeyCredential.retired_at.is_(None))
    drifted = sa.or_(
        sa.and_(is_live, ~is_held, has_access),
        sa.and_(
            is_live,
            is_held,
            sa.or_(
                GatewayKeyCredential.registered_at.is_(None),
                GatewayKeyCredential.synced_fingerprint != UserCredential.fingerprint,
                GatewayKeyCredential.synced_name.is_distinct_from(UserCredential.label),
            ),
        ),
    )
    saved = (
        sa.select(UserCredential.user_id)
        .outerjoin(
            GatewayKeyCredential,
            GatewayKeyCredential.credential_id == UserCredential.credential_id,
        )
        .where(
            UserCredential.kind == CredentialKind.API_KEY,
            UserCredential.provider.in_(saved_key_providers()),
            sa.or_(stale, drifted) if byok_enabled else stale,
        )
    )
    pending = (dead, unfinished, saved) if byok_enabled else (dead, saved)
    users = sa.union(*pending).subquery()
    return sa.select(users.c.user_id)


async def sweep_se_key_access(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle,
    store: SecretStore,
    *,
    limit: int,
    byok_enabled: bool,
) -> int:
    """Repair edits that never reached the gateway and stop SE keys that no longer work.

    Random, so users that keep failing cannot keep the others out of the bound."""
    pending = await session.scalars(
        _users_to_repair(
            lifecycle.gateway_id, datetime.now(UTC), byok_enabled=byok_enabled
        )
        .order_by(sa.func.random())
        .limit(limit)
    )
    users = list(pending)
    for user_id in users:
        await sync_saved_keys(
            session, lifecycle, store, user_id, byok_enabled=byok_enabled
        )
    return len(users)
