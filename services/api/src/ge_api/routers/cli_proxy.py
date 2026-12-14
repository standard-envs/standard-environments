"""Stream a CLI request through its saved private network."""

from __future__ import annotations

import json
from contextlib import AsyncExitStack
from uuid import UUID

import httpx
import jwt
import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import raiseload

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import Analysis, JobSubmission, TaskQaSession, UserCredential
from ge_api.deps import CoreServices, DbSession
from ge_api.services import signed_tokens
from ge_api.services.api_proxy import ProxyUse, proxy_signing_key
from ge_api.services.tailnets import peer_socket, tailnet_key
from ge_core.models.credential import CredentialKind, CredentialShapeRejected
from ge_core.ports.runner import RunStatus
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


async def _active(session: DbSession, use: ProxyUse) -> bool:
    """Authorize only the live execution named by the signed grant."""
    if use.kind == "review":
        return True
    identifier = UUID(use.subject)
    if use.kind == "job":
        job = await session.get(JobSubmission, identifier, options=[raiseload("*")])
        return bool(
            job
            and job.status == RunStatus.RUNNING
            and not job.cancel_requested_at
            and job.workflow_run_id == use.generation
        )
    if use.kind == "chat":
        chat = await session.get(TaskQaSession, identifier)
        return bool(
            chat
            and str(chat.generation) == use.generation
            and chat.status in ("starting", "running")
        )
    if use.kind == "analysis":
        analysis = await session.get(Analysis, identifier, options=[raiseload("*")])
        return bool(analysis and analysis.status == AnalysisStatus.QUEUED)
    return False


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Reject ambiguous JSON before the proxy's own decoder chooses a model."""
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON field")
    return fields


async def _authorize(
    request: Request, session: DbSession, row: UserCredential, key: str, token: str
) -> None:
    """Check the private grant and selected model before opening the owner's network."""
    try:
        claims = signed_tokens.verified(
            token, proxy_signing_key(row, key), "cli-proxy", ["sub", "jti"]
        )
        use = ProxyUse(**json.loads(claims["sub"]))
        if not await _active(session, use):
            raise HTTPException(403)
        body = json.loads(await request.body(), object_pairs_hook=_unique_fields)
        models = {name.rsplit("/", 1)[-1] for name in use.models} or set(
            row.proxy_models or ()
        )
        if not isinstance(body, dict) or body.get("model") not in models:
            raise HTTPException(403)
    except (jwt.PyJWTError, ValueError, TypeError, RecursionError):
        raise HTTPException(403) from None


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
        await _authorize(request, session, row, key, signature)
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
