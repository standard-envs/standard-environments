"""Decide frp logins and proxies: one token authorises one endpoint and
exactly its assigned port; no shared server token (ticket 144, ADR-0006)."""

from __future__ import annotations

import hmac
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ge_api.db.tables import ModelEndpoint
from ge_api.services.endpoints import effective_status
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus
from ge_core.ports.secrets import SecretNotFound, SecretStore
from ge_core.relay.plugin_protocol import (
    PluginOp,
    PluginRequest,
    PluginResponse,
    accept,
    reject,
)

__all__ = ["decide"]

_SHORT_ID = 8


async def _endpoints_for(session: AsyncSession, user: str) -> list[ModelEndpoint]:
    if len(user) != _SHORT_ID or not all(c in "0123456789abcdef" for c in user):
        return []
    prefix = f"{user[:8]}-%"
    rows = await session.scalars(
        sa.select(ModelEndpoint)
        .options(selectinload(ModelEndpoint.slot))
        .where(
            sa.cast(ModelEndpoint.endpoint_id, sa.Text).like(prefix),
            ModelEndpoint.access == EndpointAccess.RELAY,
            ModelEndpoint.revoked_at.is_(None),
        )
        .order_by(ModelEndpoint.endpoint_id)
    )
    return list(rows)


async def _authenticated(
    session: AsyncSession, store: SecretStore, request: PluginRequest
) -> ModelEndpoint | None:
    if not request.token:
        return None
    # Two live endpoints may share the eight-hex short id; the token decides.
    for endpoint in await _endpoints_for(session, request.user):
        if endpoint.connector_secret_ref is None:
            continue
        try:
            expected = await store.get(endpoint.connector_secret_ref)
        except SecretNotFound:
            continue
        if hmac.compare_digest(expected.encode("utf-8"), request.token.encode("utf-8")):
            return endpoint
    return None


def _owns_proxy(endpoint: ModelEndpoint, request: PluginRequest) -> bool:
    """False only when both sides name a run and they differ: a replaced connector."""
    return not (
        request.run_id
        and endpoint.relay_run_id
        and request.run_id != endpoint.relay_run_id
    )


async def decide(
    session: AsyncSession, store: SecretStore, request: PluginRequest
) -> PluginResponse:
    """The plugin verdict for one frps operation."""
    endpoint = await _authenticated(session, store, request)
    if endpoint is None:
        return reject("unknown relay user or token")
    # Dated after the awaited lookup, so a probe started meanwhile is older than a bind.
    now = datetime.now(UTC)
    if request.op in (PluginOp.NEW_WORK_CONN, PluginOp.NEW_USER_CONN):
        return accept()
    if request.op is PluginOp.LOGIN:
        if _owns_proxy(endpoint, request):
            endpoint.last_seen_at = now
            await session.flush()
        return accept()
    if request.op is PluginOp.NEW_PROXY:
        if request.proxy_type != "tcp":
            return reject("only a tcp proxy is allowed")
        if endpoint.slot is None or request.remote_port != endpoint.slot.port:
            return reject("remote port does not match the assigned relay port")
        if request.proxy_name not in (f"{request.user}.models", "models"):
            return reject("proxy name must be 'models'")
        # Read what a refresh committed: clearing an already-null date writes nothing.
        await session.refresh(
            endpoint,
            ["status", "last_seen_at", "relay_run_id", "last_probe_at", "probed_at"],
            with_for_update=True,
        )
        now = datetime.now(UTC)
        new_session = bool(
            request.run_id
            and endpoint.relay_run_id
            and request.run_id != endpoint.relay_run_id
        )
        if (
            new_session
            or effective_status(endpoint, now) is not EndpointStatus.CONNECTED
        ):
            # What the server offers may have changed while it was away.
            endpoint.last_probe_at = None
            # Never back past a refresh that dated it later, as refresh_endpoint does.
            if endpoint.probed_at is None or endpoint.probed_at < now:
                endpoint.probed_at = now
        endpoint.status = EndpointStatus.CONNECTED
        endpoint.relay_run_id = request.run_id or None
        endpoint.last_seen_at = now
        await session.flush()
        return accept()
    if request.op is PluginOp.CLOSE_PROXY:
        # Review (2026-11-21), shown invalid: a close needs no lock like a bind.
        # One that flushes after a refresh is newer, so DISCONNECTED is right, and
        # the refresh reads `last_seen_at` under its lock to see one mid-probe.
        if _owns_proxy(endpoint, request):
            endpoint.status = EndpointStatus.DISCONNECTED
            endpoint.relay_run_id = None
            endpoint.last_seen_at = now
            await session.flush()
        return accept()
    # PING: the proxy owner's heartbeat.
    if _owns_proxy(endpoint, request):
        endpoint.last_seen_at = now
        await session.flush()
    return accept()
