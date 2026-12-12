"""The route LiteLLM's hook calls when an SE key names a saved key the gateway does
not hold yet; a shared token guards it, and an unset token refuses it."""

from __future__ import annotations

import hmac
from contextlib import AsyncExitStack
from typing import Annotated
from uuid import UUID

import httpx
import sqlalchemy as sa
from fastapi import APIRouter, Header, HTTPException, Request, Response, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, SecretStr

from ge_api.db.tables import UserCredential
from ge_api.deps import CoreServices, DbSession
from ge_api.services.se_key_access import hold_on_first_use
from ge_api.services.tailnets import peer_socket, tailnet_key
from ge_core.adapters.litellm_proxy import proxy_egress_base
from ge_core.models.credential import CredentialKind, CredentialShapeRejected
from ge_core.models.saved_key_routes import SAVED_KEY_NAME_PATTERN
from ge_core.ports.secrets import SecretNotFound

router = APIRouter(
    prefix="/internal/gateway", tags=["internal"], include_in_schema=False
)


class SavedKeyAsk(BaseModel):
    """One SE key call's owner and the saved key its address names."""

    user_id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200, pattern=SAVED_KEY_NAME_PATTERN)


@router.post("/saved-keys", status_code=status.HTTP_204_NO_CONTENT)
async def hold_saved_key(
    body: SavedKeyAsk,
    session: DbSession,
    services: CoreServices,
    token: Annotated[str, Header(alias="x-ge-gateway-token")] = "",
) -> Response:
    """Copy the named saved key into LiteLLM; 404 when its owner has none live."""
    _authorize(services, token)
    lifecycle = services.gateway_route_lifecycle
    if lifecycle is None or not services.settings.cheaperinference_byok_enabled:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "own keys are off")
    held = await hold_on_first_use(
        session, lifecycle, services.secrets, user_id=body.user_id, name=body.name
    )
    if not held:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such saved key")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _authorize(services: CoreServices, token: str) -> str:
    """Only the private gateway can call back into the vault."""
    expected = services.settings.meter.gateway_hook_token
    if not expected or not hmac.compare_digest(expected.encode(), token.encode()):
        raise HTTPException(401, "not allowed")
    return expected


@router.post("/tailnet")
async def tailnet_request(
    request: Request,
    session: DbSession,
    services: CoreServices,
    credential_id: Annotated[UUID, Header(alias="x-ge-credential")],
    operation: Annotated[str, Header(alias="x-ge-operation")],
    signature: Annotated[str, Header(alias="x-ge-signature")],
    token: Annotated[str, Header(alias="x-ge-gateway-token")] = "",
) -> Response:
    """Rebind a gateway call to its current owner, HTTPS peer and vault key."""
    expected = _authorize(services, token)
    if operation not in {
        "messages",
        "messages/count_tokens",
        "chat/completions",
        "responses",
        "responses/compact",
        "completions",
    }:
        raise HTTPException(404)
    row = await session.scalar(
        sa.select(UserCredential).where(
            UserCredential.credential_id == credential_id,
            UserCredential.kind == CredentialKind.API_PROXY,
            UserCredential.revoked_at.is_(None),
        )
    )
    if not row or not row.tailnet_id or not row.proxy_url:
        raise HTTPException(403)
    url, network = row.proxy_url, row.tailnet_id
    try:
        key = await services.secrets.get(row.secret_ref)
        auth = await tailnet_key(session, services.secrets, row.user_id, network)
    except (CredentialShapeRejected, SecretNotFound):
        raise HTTPException(403) from None
    await session.commit()
    signed = proxy_egress_base(
        url, f"tailnet:{credential_id}:{network}", SecretStr(key), expected
    )
    if not auth or not hmac.compare_digest(
        signed.split("/")[-2].encode(), signature.encode()
    ):
        raise HTTPException(403)
    headers = {
        k: v
        for k, v in request.headers.items()
        if k
        in {
            "accept",
            "content-type",
            "content-encoding",
            "anthropic-version",
            "anthropic-beta",
            "openai-beta",
        }
    }
    if operation in {"messages", "messages/count_tokens"}:
        headers["x-api-key"] = key
        headers.setdefault("anthropic-version", "2023-06-01")
    else:
        headers["authorization"] = "Bearer " + key
    stack = AsyncExitStack()
    try:
        socket = await stack.enter_async_context(peer_socket(network, auth.secret, url))
        client = await stack.enter_async_context(
            httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(uds=socket, trust_env=False),
                timeout=600,
                trust_env=False,
            )
        )
        reply = await stack.enter_async_context(
            client.stream(
                "POST",
                url + "/v1/" + operation,
                headers=headers,
                params=str(request.query_params),
                content=request.stream(),
            )
        )
        if reply.is_redirect:
            raise HTTPException(502)
    except BaseException as exc:
        await stack.aclose()
        if isinstance(exc, (httpx.HTTPError, CredentialShapeRejected)):
            raise HTTPException(502, "Tailscale proxy unavailable") from None
        raise

    class RelayResponse(StreamingResponse):
        """Hold the upstream lease through ASGI headers, body and disconnects."""

        async def __call__(self, scope, receive, send) -> None:
            """Release all resources even if response.start fails."""
            async with stack:
                await super().__call__(scope, receive, send)

    return RelayResponse(
        reply.aiter_bytes(),
        status_code=reply.status_code,
        headers={
            k: v
            for k, v in reply.headers.items()
            if k in {"content-type", "retry-after", "x-request-id"}
        },
    )
