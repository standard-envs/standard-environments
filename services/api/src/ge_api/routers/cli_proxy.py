"""Stream a CLI request through its saved private network."""

from __future__ import annotations

import hmac
from contextlib import AsyncExitStack
from uuid import UUID

import httpx
import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from ge_api.db.tables import UserCredential
from ge_api.deps import CoreServices, DbSession
from ge_api.services.api_proxy import proxy_key
from ge_api.services.tailnets import peer_socket, tailnet_key
from ge_core.models.credential import CredentialKind, CredentialShapeRejected
from ge_core.ports.secrets import SecretNotFound

router = APIRouter(prefix="/cli-proxy", include_in_schema=False)


@router.post("/{credential_id}/v1/{operation:path}")
async def cli_tailnet(
    request: Request,
    session: DbSession,
    services: CoreServices,
    credential_id: UUID,
    operation: str,
) -> Response:
    """Carry the CLI's HTTP request unchanged across its owner's private network."""
    key = request.headers.get("x-api-key") or request.headers.get(
        "authorization", ""
    ).removeprefix("Bearer ")
    if not key:
        raise HTTPException(401)
    return await _relay(request, session, services, credential_id, operation, key)


async def _relay(
    request: Request,
    session: DbSession,
    services: CoreServices,
    credential_id: UUID,
    operation: str,
    signature: str,
) -> Response:
    """Resolve one private connection and hold its lease until the response closes."""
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
        if not hmac.compare_digest(proxy_key(row, key).encode(), signature.encode()):
            raise HTTPException(403)
        auth = await tailnet_key(session, services.secrets, row.user_id, network)
    except (CredentialShapeRejected, SecretNotFound):
        raise HTTPException(403) from None
    await session.commit()
    if not auth:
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
            "user-agent",
            "originator",
            "session_id",
            "x-client-request-id",
            "x-codex-turn-metadata",
            "x-codex-beta-features",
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
