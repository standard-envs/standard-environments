"""The WorkOS webhook, a signed hint that runs the Events API catch-up."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Literal, NamedTuple, cast

import httpx
from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.session import get_sessionmaker
from ge_api.deps import ApiConfig, CoreServices
from ge_api.services.identity import (
    DatabasePrincipalRepository,
    ProfileRefreshOutcome,
)
from ge_api.services.identity_lifecycle import (
    IdentityLifecycle,
    SessionRevokedEvent,
    WorkOSEventFeed,
)
from ge_api.services.people import (
    InvitationSnapshotOutcome,
    begin_invitation_snapshot,
    store_directory_state,
)
from ge_api.services.workos_invitations import WorkOSInvitations
from ge_api.services.workos_users import WorkOSUsers
from ge_api.services.workos_webhook import event_type, signature_matches
from ge_core.adapters.oidc_identity import workos_provider

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/workos", tags=["workos"], include_in_schema=False)


class _UpdatedUser(BaseModel):
    """Subject id carried by a `user.updated` hint."""

    id: str = Field(pattern=r"^user_[A-Za-z0-9]+$")


class _UserUpdatedEvent(BaseModel):
    """Minimal validated hint shape for `user.updated`; body fields are not applied."""

    model_config = ConfigDict(hide_input_in_errors=True)

    event: Literal["user.updated"]
    data: _UpdatedUser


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


class _Hint(NamedTuple):
    """Verified delivery and dependencies shared by the WorkOS hint handlers."""

    request: Request
    body: bytes
    client_id: str | None
    lifecycle: IdentityLifecycle
    feed: WorkOSEventFeed
    sessions: async_sessionmaker[AsyncSession]
    provider: str
    configured: bool
    interval_seconds: int
    api_key: str = ""
    transport: httpx.AsyncBaseTransport | None = None


async def _drain_deletions(hint: _Hint) -> int:
    """Apply deletions under the existing per-process webhook lock."""
    async with _lock(hint.request):
        await hint.lifecycle.drain(hint.feed.fetch)
        async with hint.sessions() as session, session.begin():
            await store_directory_state(
                session,
                provider=hint.provider,
                configured=hint.configured,
                interval_seconds=hint.interval_seconds,
                pending=None,
            )
    return status.HTTP_200_OK


async def _drain_revocations(hint: _Hint) -> int:
    """Acknowledge a potentially relevant revocation once its feed row is durable."""
    try:
        event = SessionRevokedEvent.model_validate_json(hint.body)
    except ValidationError:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "invalid session event"
        ) from None
    if event.may_match_application(hint.client_id):
        # Revocation inserts are idempotent and cursor updates compare the old cursor.
        # Concurrent hints may overlap without sharing the deletion lock.
        await hint.lifecycle.drain_revocations(hint.feed.fetch_revocations)
        if not await hint.lifecycle.session_is_revoked(event.data.id):
            return status.HTTP_503_SERVICE_UNAVAILABLE
    return status.HTTP_200_OK


async def _refresh_user_profile(hint: _Hint) -> int:
    """Fetch the authoritative WorkOS user and update only an existing account."""
    try:
        event = _UserUpdatedEvent.model_validate_json(hint.body)
    except ValidationError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid user event") from None
    repository = DatabasePrincipalRepository(
        hint.sessions,
        workos_users=WorkOSUsers(hint.api_key, hint.provider, transport=hint.transport),
    )
    outcome = await repository.refresh_existing_profile(hint.provider, event.data.id)
    if outcome is ProfileRefreshOutcome.STALE_EMAIL:
        return status.HTTP_503_SERVICE_UNAVAILABLE
    return status.HTTP_200_OK


async def _refresh_invitations(hint: _Hint) -> int:
    """Fetch the authoritative pending invitation list; retry if epoch moved."""
    async with hint.sessions() as session, session.begin():
        captured, token = await begin_invitation_snapshot(session)
    pending = await WorkOSInvitations(hint.api_key, transport=hint.transport).pending()
    async with hint.sessions() as session, session.begin():
        outcome = await store_directory_state(
            session,
            provider=hint.provider,
            configured=hint.configured,
            interval_seconds=hint.interval_seconds,
            pending=pending,
            replace_epoch=captured,
            snapshot_token=token,
        )
    if outcome is InvitationSnapshotOutcome.EPOCH_MOVED:
        return status.HTTP_503_SERVICE_UNAVAILABLE
    return status.HTTP_200_OK


HINTS: dict[str, Callable[[_Hint], Awaitable[int]]] = {
    "user.deleted": _drain_deletions,
    "user.updated": _refresh_user_profile,
    "session.revoked": _drain_revocations,
    "invitation.created": _refresh_invitations,
    "invitation.accepted": _refresh_invitations,
    "invitation.resent": _refresh_invitations,
    "invitation.revoked": _refresh_invitations,
}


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
    handler = HINTS.get(event) if event is not None else None
    if handler is None:
        return Response(status_code=status.HTTP_200_OK)
    identity = services.settings.identity
    try:
        provider = workos_provider(identity)
        sessions = (
            getattr(request.app.state, "sessionmaker", None) or get_sessionmaker()
        )
        transport = cast(
            httpx.AsyncBaseTransport | None,
            getattr(request.app.state, "workos_events_transport", None),
        )
        result = await handler(
            _Hint(
                request=request,
                body=body,
                client_id=identity.workos_client_id,
                lifecycle=IdentityLifecycle(sessions, provider),
                feed=WorkOSEventFeed(key, transport=transport),
                sessions=sessions,
                provider=provider,
                configured=bool(identity.workos_client_id),
                interval_seconds=api.identity_sync_interval_seconds,
                api_key=key,
                transport=transport,
            )
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception("WorkOS webhook catch-up failed")
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "catch-up failed"
        ) from None
    return Response(status_code=result)
