"""The WorkOS webhook, a signed hint that runs the Events API catch-up."""

from __future__ import annotations

import asyncio
import logging
from typing import cast

import httpx
from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import SecretStr, ValidationError

from ge_api.db.session import get_sessionmaker
from ge_api.deps import ApiConfig, CoreServices
from ge_api.services.identity_lifecycle import (
    IdentityLifecycle,
    SessionRevokedEvent,
    WorkOSEventFeed,
)
from ge_api.services.workos_webhook import event_type, signature_matches
from ge_core.adapters.oidc_identity import workos_provider

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/workos", tags=["workos"], include_in_schema=False)


def _value(secret: SecretStr | None) -> str | None:
    """The secret's text, or None when it is unset or empty."""
    return (secret.get_secret_value() or None) if secret is not None else None


def _lock(request: Request) -> asyncio.Lock:
    """One catch-up per process at a time: a burst waits here, not on the pool."""
    lock = getattr(request.app.state, "workos_webhook_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        request.app.state.workos_webhook_lock = lock
    return cast(asyncio.Lock, lock)


@router.post("/webhook")
async def workos_webhook(
    request: Request, api: ApiConfig, services: CoreServices
) -> Response:
    """Verify a WorkOS delivery, then run the catch-up its event type asks for."""
    secret, key = _value(api.workos_webhook_secret), _value(api.workos_api_key)
    if secret is None or key is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "not found")
    body = await request.body()
    header = request.headers.get("workos-signature", "")
    if not signature_matches(secret, header, body):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid signature")
    event = event_type(body)
    if event not in ("user.deleted", "session.revoked"):
        return Response(status_code=status.HTTP_200_OK)
    identity = services.settings.identity
    revocation = None
    if event == "session.revoked":
        try:
            revocation = SessionRevokedEvent.model_validate_json(body)
        except ValidationError:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "invalid session event"
            ) from None
        if revocation.context.client_id != identity.workos_client_id:
            return Response(status_code=status.HTTP_200_OK)
    sessions = getattr(request.app.state, "sessionmaker", None) or get_sessionmaker()
    transport = cast(
        httpx.AsyncBaseTransport | None,
        getattr(request.app.state, "workos_events_transport", None),
    )
    try:
        lifecycle = IdentityLifecycle(sessions, workos_provider(identity))
        feed = WorkOSEventFeed(key, transport=transport)
        if revocation is None:
            async with _lock(request):
                await lifecycle.drain(feed.fetch)
        else:
            await lifecycle.drain_revocations(feed.fetch_revocations)
            if not await lifecycle.session_is_revoked(revocation.data.id):
                return Response(status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
    except Exception:
        logger.exception("WorkOS webhook catch-up failed")
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "catch-up failed"
        ) from None
    return Response(status_code=status.HTTP_200_OK)
