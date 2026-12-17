"""Stream a CLI request through its saved private network."""

from __future__ import annotations

import errno
import json
import mmap
import os
import re
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from uuid import UUID

import anyio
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
from ge_api.services.tailnets import peer_transport, tailnet_key
from ge_core.models.credential import CredentialKind, CredentialShapeRejected
from ge_core.ports.runner import RunStatus
from ge_core.ports.secrets import SecretNotFound
from ge_core.storage_stream import STREAM_CHUNK_BYTES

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
        job = await session.get(
            JobSubmission, identifier, populate_existing=True, options=[raiseload("*")]
        )
        return bool(
            job
            and job.status == RunStatus.RUNNING
            and not job.cancel_requested_at
            and job.workflow_run_id == use.generation
        )
    if use.kind == "chat":
        chat = await session.get(TaskQaSession, identifier, populate_existing=True)
        return bool(
            chat
            and str(chat.generation) == use.generation
            and chat.status in ("starting", "running")
        )
    if use.kind == "analysis":
        analysis = await session.get(
            Analysis, identifier, populate_existing=True, options=[raiseload("*")]
        )
        return bool(analysis and analysis.status == AnalysisStatus.QUEUED)
    return False


# Skip escaped characters and strings without copying prompt or tool payloads.
_TOKEN = re.compile(rb'"[^"\\]*+(?:\\.[^"\\]*+)*+"|[{}\[\],:]')


def _check_model(fd: int, models: set[str]) -> str:
    """Inspect one top-level model in the original bytes, including escaped names."""
    depth = 0
    found: str | None = None
    field = False
    previous = b""
    # One Unicode scalar occupies at most two JSON \u escapes plus quotes.
    longest = 12 * max(map(len, models | {"model"})) + 2
    with mmap.mmap(fd, 0, access=mmap.ACCESS_READ) as data:
        if not re.match(rb"[ \t\r\n]*+\{", data):
            raise ValueError("expected JSON object")
        for match in _TOKEN.finditer(data):
            start, end = match.span()
            token = data[start : start + 1]
            if depth == 1 and field and previous == b":" and token != b'"':
                raise ValueError("invalid model")
            if depth == 1 and token == b'"':
                value = json.loads(data[start:end]) if end - start <= longest else None
                if previous in (b"{", b","):
                    field = value is not None and value.casefold() == "model"
                    if field and (value != "model" or found is not None):
                        raise ValueError("ambiguous model field")
                elif previous == b":" and field:
                    if value not in models:
                        raise ValueError("other model")
                    found = value
            if token in (b"{", b"["):
                if not depth and previous:
                    raise ValueError("multiple objects")
                depth += 1
            elif token in (b"}", b"]"):
                depth -= 1
            previous = token
    if found is None or depth:
        raise ValueError("missing model")
    return found


async def _authorize(
    session: DbSession, row: UserCredential, key: str, token: str
) -> set[str]:
    """Verify the grant against the current credential and execution."""
    try:
        claims = signed_tokens.verified(
            token, proxy_signing_key(row, key), "cli-proxy", ["sub", "jti"]
        )
        use = ProxyUse(**json.loads(claims["sub"]))
        if not await _active(session, use):
            raise HTTPException(403)
        # A refresh changes future choices. A CLI agent or judge left to its
        # default uses the saved list. Explicit selections stay pinned to the grant.
        return {name.rsplit("/", 1)[-1] for name in use.models} or set(
            row.proxy_models or ()
        )
    except (jwt.PyJWTError, ValueError, TypeError, RecursionError):
        raise HTTPException(403) from None


@asynccontextmanager
async def _request_content(
    request: Request, session: DbSession, row: UserCredential, key: str, token: str
) -> AsyncIterator[tuple[str, AsyncIterator[bytes]]]:
    """Spool the CLI request privately and replay it after model validation."""
    models = await _authorize(session, row, key, token)
    await session.commit()  # Release the database connection during the upload.
    # The model may follow the entire prompt. Keep those bytes off the heap
    # until the complete object has been checked, then close on request delivery.
    async with anyio.TemporaryFile(
        mode="w+b", dir=os.getenv("GE_CLI_PROXY_SPOOL")
    ) as body:
        async for chunk in request.stream():
            await body.write(chunk)
        await body.seek(0)
        try:
            model = await anyio.to_thread.run_sync(
                _check_model, body.wrapped.fileno(), models
            )
        except (ValueError, TypeError):
            raise HTTPException(403) from None

        async def chunks() -> AsyncIterator[bytes]:
            """Replay the original request in bounded reads."""
            while chunk := await body.read(STREAM_CHUNK_BYTES):
                yield chunk
            await body.aclose()

        yield model, chunks()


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
    credential = (
        sa.select(UserCredential)
        .execution_options(populate_existing=True)
        .where(
            UserCredential.credential_id == credential_id,
            UserCredential.kind == CredentialKind.API_PROXY,
            UserCredential.revoked_at.is_(None),
        )
    )
    row = await session.scalar(credential)
    if not row or not row.tailnet_id or not row.proxy_url:
        raise HTTPException(403)
    url, network, owner = row.proxy_url, row.tailnet_id, row.user_id
    stack = AsyncExitStack()
    try:
        key = await services.secrets.get(row.secret_ref)
        model, content = await stack.enter_async_context(
            _request_content(request, session, row, key, signature)
        )
        # A slow upload can outlive the launch, credential or signed review order.
        current = await session.scalar(credential)
        if current is None:
            raise HTTPException(403)
        key = await services.secrets.get(current.secret_ref)
        if model not in await _authorize(session, current, key, signature):
            raise HTTPException(403)
        auth = await tailnet_key(session, services.secrets, owner, network)
        if not auth:
            raise HTTPException(403)
        await session.commit()
    except BaseException as exc:
        await stack.aclose()
        if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
            raise HTTPException(
                507, "Private CLI proxy upload storage is full."
            ) from None
        if isinstance(exc, (CredentialShapeRejected, SecretNotFound)):
            raise HTTPException(403) from None
        raise
    headers = {
        k: v
        for k, v in request.headers.items()
        if k
        in {
            "accept",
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
    # The peer must read the same plain JSON bytes that supplied the model.
    headers["content-type"] = "application/json"
    headers["accept-encoding"] = "identity"
    if operation in {"messages", "messages/count_tokens"}:
        headers["x-api-key"] = key
        headers.setdefault("anthropic-version", "2023-06-01")
    else:
        headers["authorization"] = "Bearer " + key
    try:
        pool = await stack.enter_async_context(
            peer_transport(network, auth.secret, url)
        )
        # Each request has its own cookie jar. The peer lease owns and closes the pool.
        client = httpx.AsyncClient(transport=pool, timeout=600, trust_env=False)
        reply = await stack.enter_async_context(
            client.stream(
                "POST",
                url + "/v1/" + operation,
                headers=headers,
                params=str(request.query_params),
                content=content,
            )
        )
        if (
            reply.is_redirect
            or reply.headers.get("content-encoding", "identity").strip().lower()
            != "identity"
        ):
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
        reply.aiter_raw(),
        status_code=reply.status_code,
        headers={
            k: v
            for k, v in reply.headers.items()
            if k in {"content-type", "retry-after", "x-request-id"}
        },
    )
