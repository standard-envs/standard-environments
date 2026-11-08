"""Stand-ins for the WorkOS webhook tests: the recorded delivery, a fake Events API
and the app wiring (the delivery is described in fixtures/workos_webhooks/README.md)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from dataclasses import dataclass, replace
from pathlib import Path

import httpx
import sqlalchemy as sa
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ge_api.db.tables.identity import IdentityDeletion, IdentityEventCursor
from ge_api.settings import get_api_settings
from ge_core.adapters.oidc_identity import workos_provider

FIXTURES = Path(__file__).parent / "fixtures" / "workos_webhooks"
BODY = (FIXTURES / "user_deleted.json").read_bytes()
# Made by @workos-inc/node@10.14.0 `webhooks.computeSignature` with SECRET, not by us.
SIGNATURE = (FIXTURES / "user_deleted.sig").read_text().strip()
SECRET = "whsec_test_fixture"
API_KEY = "sk_test_synthetic"
STAMP = "1794092944337"


def sign(body: bytes, *, secret: str = SECRET, stamp: str = STAMP) -> str:
    """A header in WorkOS's format over `body`, for bodies the SDK never signed."""
    digest = hmac.new(
        secret.encode(), f"{stamp}.".encode() + body, hashlib.sha256
    ).hexdigest()
    return f"t={stamp}, v1={digest}"


def deleted_event(number: int) -> dict:
    """The recorded `user.deleted` event with its ids moved to ones the test owns."""
    event = json.loads(BODY)
    event["id"] = f"event_{number:04d}"
    event["data"]["id"] = f"user_{number:04d}"
    return event


class EventsApi:
    """GET /events over an ascending list: honours `after` and `limit`."""

    def __init__(
        self,
        events: list[dict],
        *,
        ignore_after: bool = False,
        delay: float = 0.0,
        status: int = 200,
    ) -> None:
        """Hold the events, and how this stand-in misbehaves, if it does."""
        self.events = events
        self.ignore_after = ignore_after
        self.delay = delay
        self.status = status
        self.calls: list[dict[str, str]] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        """Answer one list request with the page that follows `after`."""
        params = dict(request.url.params)
        self.calls.append(params)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.status != 200:
            return httpx.Response(self.status)
        ids = [event["id"] for event in self.events]
        if self.ignore_after or "after" not in params:
            start = 0
        else:
            start = ids.index(params["after"]) + 1
        page = self.events[start : start + int(params["limit"])]
        after = page[-1]["id"] if page else None
        return httpx.Response(
            200,
            json={"object": "list", "data": page, "list_metadata": {"after": after}},
        )


@dataclass(frozen=True)
class Wired:
    """What a test reads after wiring: the feed stand-in, provider and sessions."""

    events: EventsApi
    provider: str
    sessions: async_sessionmaker[AsyncSession]


def wire_workos(
    api_app,
    sessions: async_sessionmaker[AsyncSession],
    events: EventsApi,
    *,
    secret: str | None = SECRET,
    key: str | None = API_KEY,
) -> Wired:
    """Give the app a WorkOS identity, both secrets (None unsets), sessions, feed."""
    services = api_app.state.services
    identity = services.settings.identity.model_copy(
        update={
            "workos_client_id": "client_01TEST",
            "oidc_issuer": "https://api.workos.com/",
        }
    )
    api_app.state.services = replace(
        services, settings=services.settings.model_copy(update={"identity": identity})
    )
    api_app.state.api_settings = get_api_settings().model_copy(
        update={
            "workos_api_key": SecretStr(key) if key else None,
            "workos_webhook_secret": SecretStr(secret) if secret else None,
        }
    )
    api_app.state.sessionmaker = sessions
    api_app.state.workos_events_transport = httpx.MockTransport(events)
    return Wired(events, workos_provider(identity), sessions)


def own_sessions(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Sessions over the test's own database, committing as the route's do."""
    return async_sessionmaker(engine, expire_on_commit=False)


async def deliver(
    client: httpx.AsyncClient,
    body: bytes = BODY,
    signature: str | bytes | None = SIGNATURE,
) -> httpx.Response:
    """POST a delivery the way WorkOS does: raw bytes and the signature header."""
    headers = {b"Content-Type": b"application/json"}
    if signature is not None:
        raw = signature if isinstance(signature, bytes) else signature.encode()
        headers[b"WorkOS-Signature"] = raw
    return await client.post("/workos/webhook", content=body, headers=headers)


async def tombstones(wired: Wired) -> list[str]:
    """The deleted subjects stored for the wired provider, sorted."""
    async with wired.sessions() as session:
        return sorted(
            await session.scalars(
                sa.select(IdentityDeletion.subject).where(
                    IdentityDeletion.provider == wired.provider
                )
            )
        )


async def cursor_of(wired: Wired) -> IdentityEventCursor | None:
    """The wired provider's cursor row, or None before the first catch-up."""
    async with wired.sessions() as session:
        return await session.get(IdentityEventCursor, wired.provider)
