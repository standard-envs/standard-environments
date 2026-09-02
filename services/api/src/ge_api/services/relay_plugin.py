"""Decide frp logins and proxies for relay endpoints (ticket 144, ADR-0006).

One token authorises one endpoint and exactly its assigned port. The connector
names itself after the endpoint's short id, so the lookup is a prefix match on
the endpoint id and the token is compared in constant time against the
endpoint's own secret. Nothing here trusts a shared server token.
"""

from __future__ import annotations

import hmac
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ge_api.db.tables import ModelEndpoint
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


async def _endpoint_for(session: AsyncSession, user: str) -> ModelEndpoint | None:
    if len(user) != _SHORT_ID or not all(c in "0123456789abcdef" for c in user):
        return None
    prefix = f"{user[:8]}-%"
    return await session.scalar(
        sa.select(ModelEndpoint)
        .options(selectinload(ModelEndpoint.slot))
        .where(
            sa.cast(ModelEndpoint.endpoint_id, sa.Text).like(prefix),
            ModelEndpoint.access == EndpointAccess.RELAY,
            ModelEndpoint.revoked_at.is_(None),
        )
        .limit(2)
    )


async def _authenticated(
    session: AsyncSession, store: SecretStore, request: PluginRequest
) -> ModelEndpoint | None:
    endpoint = await _endpoint_for(session, request.user)
    if endpoint is None or endpoint.connector_secret_ref is None:
        return None
    try:
        expected = await store.get(endpoint.connector_secret_ref)
    except SecretNotFound:
        return None
    if not request.token or not hmac.compare_digest(expected, request.token):
        return None
    return endpoint


async def decide(
    session: AsyncSession, store: SecretStore, request: PluginRequest
) -> PluginResponse:
    """The plugin verdict for one frps operation."""
    now = datetime.now(UTC)
    if request.op in (PluginOp.NEW_WORK_CONN, PluginOp.NEW_USER_CONN):
        return accept()
    endpoint = await _authenticated(session, store, request)
    if endpoint is None:
        return reject("unknown relay user or token")
    if request.op is PluginOp.LOGIN:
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
        endpoint.status = EndpointStatus.CONNECTED
        endpoint.last_seen_at = now
        await session.flush()
        return accept()
    if request.op is PluginOp.CLOSE_PROXY:
        endpoint.status = EndpointStatus.DISCONNECTED
        endpoint.last_seen_at = now
        await session.flush()
        return accept()
    if request.op is PluginOp.PING:
        endpoint.last_seen_at = now
        await session.flush()
        return accept()
    return reject(f"unsupported operation {request.op.value}")
