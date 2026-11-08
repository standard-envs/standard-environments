"""Keys made in Settings that call any model, from any machine, on one saved API key.

The saved key lives on the gateway as one named credential with two catch-all
entries; each key is a LiteLLM key allowed only those entries. Lock order everywhere
is credential admission, then the gateway row, then the credential row.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import GatewayKey, GatewayKeyCredential, User, UserCredential
from ge_api.services.credentials import (
    credential_health,
    list_credentials,
    lock_credential_admission_scope,
    read_credential,
    resolve_gateway_api_key,
)
from ge_api.services.identity import can_sign_in
from ge_core.models.credential import RUNNABLE_HEALTH, CredentialKind
from ge_core.models.gateway_keys import gateway_key_route, gateway_key_text
from ge_core.ports.gateway_route import GatewayRouteLifecycle
from ge_core.ports.secrets import SecretStore
from ge_core.scrubber import scrub as shape_scrub

__all__ = [
    "GatewayKeyRefused",
    "gateway_key_options",
    "issue_gateway_key",
    "list_gateway_keys",
    "revoke_own_gateway_key",
    "sweep_gateway_keys",
    "sync_gateway_credential",
]

logger = logging.getLogger(__name__)


class GatewayKeyRefused(Exception):
    """This saved credential cannot back a gateway key; the message says why."""


async def issue_gateway_key(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle,
    store: SecretStore,
    *,
    user_id: str,
    credential_id: UUID,
    label: str,
    expires_in_days: int,
) -> tuple[GatewayKey, UserCredential, str]:
    """Put the saved key on the gateway if needed and mint a key on it.

    The key's text is returned once and is never stored here."""
    credential = await read_credential(
        session, credential_id=credential_id, user_id=user_id
    )
    route = gateway_key_route(credential_id, credential.provider)
    if credential.kind is not CredentialKind.API_KEY or route is None:
        raise GatewayKeyRefused("only a saved API key can back a gateway key")
    # As job admission does: a revoke either waits and sees this key, or wins and
    # is seen here, so no key outlives its credential.
    await lock_credential_admission_scope(session, credential_id=credential_id)
    held = await session.get(
        GatewayKeyCredential,
        credential_id,
        populate_existing=True,
        with_for_update=True,
    )
    await session.refresh(credential)
    api_key = await resolve_gateway_api_key(
        session, store, credential_id=credential_id, user_id=user_id
    )
    now = datetime.now(UTC)
    if held is None:
        held = GatewayKeyCredential(
            credential_id=credential_id,
            gateway_id=lifecycle.gateway_id,
            synced_fingerprint=credential.fingerprint,
        )
        session.add(held)
        await session.flush()
    key_id = uuid4()
    key = gateway_key_text(credential_id)
    try:
        if held.registered_at is None or held.gateway_id != lifecycle.gateway_id:
            await lifecycle.register_gateway_credential(route, api_key)
            held.registered_at = now
            held.gateway_id = lifecycle.gateway_id
        elif held.synced_fingerprint != credential.fingerprint:
            for gateway_id in await _gateways_holding(session, lifecycle, held):
                await lifecycle.replace_gateway_credential(
                    route, api_key, gateway_id=gateway_id
                )
        # Review (PR 1650): a replace failing on a kept old gateway, then a cutover,
        # then a new key would leave that one copy stale. Each of those is rare, and a
        # revoke still reaches every gateway a key was minted on.
        held.synced_fingerprint = credential.fingerprint
        token_id = await lifecycle.mint_gateway_key(
            route,
            key=key,
            alias=f"ge-gw-key-{key_id}",
            days=expires_in_days,
            user_id=user_id,
        )
    except Exception:
        # The saved key may be on the gateway now: keep the row so a revoke clears it.
        # Review (PR 1650): a mint that timed out may leave a token with no row, but its
        # text lived only in this failed call, so nobody can present it, and it expires.
        # A cancelled request skips this; no caller got a key, so nothing can reach it.
        await session.commit()
        raise
    row = GatewayKey(
        key_id=key_id,
        user_id=user_id,
        credential_id=credential_id,
        gateway_id=lifecycle.gateway_id,
        label=label,
        token_id=token_id,
        last_four=key[-4:],
        created_at=now,
        expires_at=now + timedelta(days=expires_in_days),
    )
    session.add(row)
    try:
        await session.flush()
    except BaseException:
        await lifecycle.revoke_gateway_key(token_id, gateway_id=lifecycle.gateway_id)
        raise
    return row, credential, key


async def gateway_key_options(
    session: AsyncSession, user_id: str
) -> list[UserCredential]:
    """The caller's saved keys a new gateway key can be made on, by `issue`'s rule."""
    return [
        credential
        for credential in await list_credentials(session, user_id=user_id)
        if credential.kind is CredentialKind.API_KEY
        and gateway_key_route(credential.credential_id, credential.provider) is not None
        and credential_health(credential) in RUNNABLE_HEALTH
    ]


async def list_gateway_keys(
    session: AsyncSession, user_id: str
) -> list[tuple[GatewayKey, UserCredential]]:
    """The caller's keys that still work, newest first, each with its saved key."""
    rows = await session.execute(
        sa.select(GatewayKey, UserCredential)
        .join(UserCredential, UserCredential.credential_id == GatewayKey.credential_id)
        .where(
            GatewayKey.user_id == user_id,
            GatewayKey.revoked_at.is_(None),
            GatewayKey.expires_at > datetime.now(UTC),
        )
        .order_by(GatewayKey.created_at.desc())
    )
    return [(key, credential) for key, credential in rows]


async def revoke_own_gateway_key(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle,
    *,
    user_id: str,
    key_id: UUID,
) -> bool:
    """Revoke on the gateway first, so the page never calls a working key dead.

    False when the key is not the caller's or is already revoked."""
    row = await session.get(GatewayKey, key_id, with_for_update=True)
    if row is None or row.user_id != user_id or row.revoked_at is not None:
        return False
    await lifecycle.revoke_gateway_key(row.token_id, gateway_id=row.gateway_id)
    row.revoked_at = datetime.now(UTC)
    await session.flush()
    return True


async def _gateways_holding(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle,
    held: GatewayKeyCredential,
) -> list[str]:
    """Each reachable gateway with a copy of this saved key: the one on record, and any
    a key was minted on, since a key made after a cutover moves the record."""
    minted = await session.scalars(
        sa.select(GatewayKey.gateway_id)
        .where(GatewayKey.credential_id == held.credential_id)
        .distinct()
    )
    return sorted({held.gateway_id, *minted} & lifecycle.gateway_ids)


async def _converge(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle,
    store: SecretStore,
    held: GatewayKeyCredential,
) -> None:
    """Bring the gateway to this saved key's state. Every gateway call here is safe to
    repeat, so the next pass finishes whatever a failure interrupted."""
    credential = await session.get(
        UserCredential, held.credential_id, populate_existing=True
    )
    if credential is None or held.retired_at is not None:
        return
    route = gateway_key_route(credential.credential_id, credential.provider)
    if route is None:
        raise RuntimeError("gateway key credential names no provider row")
    owner_can_sign_in = await session.scalar(
        sa.select(can_sign_in()).where(User.user_id == credential.user_id)
    )
    if credential.revoked_at is not None or not owner_can_sign_in:
        keys = await session.scalars(
            sa.select(GatewayKey)
            .where(
                GatewayKey.credential_id == credential.credential_id,
                GatewayKey.revoked_at.is_(None),
            )
            .order_by(GatewayKey.key_id)
            .with_for_update()
        )
        # Keys first: a blanked credential behind a live key would still be called.
        # Review (PR 1650): one pass takes them all so a saved key never sits half
        # revoked; slowing the sweep would take thousands of keys on one saved key.
        for key in keys.all():
            await lifecycle.revoke_gateway_key(key.token_id, gateway_id=key.gateway_id)
            key.revoked_at = datetime.now(UTC)
    if credential.revoked_at is not None:
        for gateway_id in await _gateways_holding(session, lifecycle, held):
            await lifecycle.retire_gateway_credential(route, gateway_id=gateway_id)
        held.retired_at = datetime.now(UTC)
    elif held.synced_fingerprint != credential.fingerprint:
        api_key = await resolve_gateway_api_key(
            session,
            store,
            credential_id=credential.credential_id,
            user_id=credential.user_id,
        )
        for gateway_id in await _gateways_holding(session, lifecycle, held):
            await lifecycle.replace_gateway_credential(
                route, api_key, gateway_id=gateway_id
            )
        held.synced_fingerprint = credential.fingerprint
    await session.flush()


def _log_pending(credential_id: UUID, exc: Exception) -> None:
    """Record a repair left for the next pass, with its cause scrubbed."""
    logger.warning(
        "gateway key credential %s still pending: %s",
        credential_id,
        shape_scrub(f"{type(exc).__name__}: {exc}")[:300],
    )


async def sync_gateway_credential(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle | None,
    store: SecretStore,
    credential_id: UUID,
) -> None:
    """Tell the gateway about a committed edit now; a failure is left to the sweep,
    so a saved edit always answers. Costs no gateway call with no keys on it."""
    if lifecycle is None:
        return
    try:
        await lock_credential_admission_scope(session, credential_id=credential_id)
        held = await session.get(
            GatewayKeyCredential,
            credential_id,
            populate_existing=True,
            with_for_update=True,
        )
        if held is not None and held.gateway_id in lifecycle.gateway_ids:
            await _converge(session, lifecycle, store, held)
        await session.commit()
    except Exception as exc:  # noqa: BLE001 -- the sweep retries; the edit is already saved
        _log_pending(credential_id, exc)
        await session.rollback()


async def sweep_gateway_keys(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle,
    store: SecretStore,
    *,
    limit: int,
) -> int:
    """Repair saved keys whose edit never reached the gateway, and take away the keys of
    owners who can no longer sign in. Returns how many were brought up to date."""
    has_live_key = sa.exists().where(
        GatewayKey.credential_id == GatewayKeyCredential.credential_id,
        GatewayKey.revoked_at.is_(None),
    )
    pending = await session.scalars(
        sa.select(GatewayKeyCredential)
        .join(
            UserCredential,
            UserCredential.credential_id == GatewayKeyCredential.credential_id,
        )
        .join(User, User.user_id == UserCredential.user_id)
        .where(
            GatewayKeyCredential.gateway_id.in_(lifecycle.gateway_ids),
            GatewayKeyCredential.retired_at.is_(None),
            sa.or_(
                UserCredential.revoked_at.is_not(None),
                UserCredential.fingerprint != GatewayKeyCredential.synced_fingerprint,
                sa.and_(~can_sign_in(), has_live_key),
            ),
        )
        # Random, so rows that keep failing cannot keep the others out of the bound.
        .order_by(sa.func.random())
        .limit(limit)
        .with_for_update(of=GatewayKeyCredential, skip_locked=True)
    )
    repaired = 0
    for held in pending.all():
        try:
            await _converge(session, lifecycle, store, held)
        except Exception as exc:  # noqa: BLE001 -- retried next pass; never blocks the loop
            # Review (PR 1650): no savepoint on purpose. A key revoked before this
            # failure really is gone from the gateway, so its row stays revoked.
            _log_pending(held.credential_id, exc)
            continue
        repaired += 1
    await session.flush()
    return repaired
