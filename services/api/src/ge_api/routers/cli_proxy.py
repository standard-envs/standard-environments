"""Stream a CLI request through its saved private network."""

from __future__ import annotations

import errno
import json
import mmap
import os
import re
from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

import anyio
import httpx
import jwt
import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import raiseload

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import (
    Analysis,
    JobCredential,
    JobEnv,
    JobSeatCredential,
    JobSubmission,
    TaskQaSession,
    UserCredential,
)
from ge_api.deps import CoreServices, DbSession
from ge_api.services import signed_tokens
from ge_api.services.api_proxy import (
    GEMINI_MODEL_SLUG_RE,
    GEMINI_NATIVE_CHANNEL_NAME,
    GEMINI_NATIVE_HARNESSES,
    GEMINI_NATIVE_PROVIDERS,
    ProxyUse,
    proxy_signing_key,
    public_address,
    team_proxy_channel_for,
    validate_team_proxy_binding,
    validate_team_proxy_use,
)
from ge_api.services.tailnets import peer_transport, tailnet_key
from ge_cli_core.models.job_env import judge_provider_for_selector
from ge_cli_core.models.model_providers import ModelSurface
from ge_core.models.credential import (
    CredentialKind,
    CredentialRole,
    CredentialShapeRejected,
)
from ge_core.models.self_hosted import validate_public_base_url
from ge_core.ports.runner import RunStatus
from ge_core.ports.secrets import SecretNotFound
from ge_core.storage_stream import STREAM_CHUNK_BYTES

router = APIRouter(prefix="/cli-proxy", include_in_schema=False)

_V1_OPERATIONS = frozenset(
    {
        "messages",
        "messages/count_tokens",
        "chat/completions",
        "responses",
        "responses/compact",
        "completions",
    }
)
_TEAM_V1_PROTOCOL_OPERATIONS: Mapping[str, frozenset[str]] = {
    "messages": frozenset({"messages", "messages/count_tokens"}),
    "responses": frozenset({"responses", "responses/compact"}),
    "chat_completions": frozenset({"chat/completions"}),
    "openai": frozenset({"chat/completions"}),
}
_GEMINI_NATIVE_ACTIONS = frozenset(
    {"generateContent", "streamGenerateContent", "countTokens"}
)
_GEMINI_ALLOWED_QUERY_KEYS = frozenset({"alt"})
_CREDENTIAL_QUERY_KEYS = frozenset({"key", "api_key", "access_token"})
_ENCODED_PATH_TRICKS = ("%2f", "%5c", "%2e", "%3f", "%23", "%3a")
_FORWARDED_HEADERS = frozenset(
    {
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
)


@dataclass(frozen=True)
class _AuthorizedGrant:
    """Verified CLI proxy grant scope for one request."""

    models: frozenset[str]
    team: bool
    protocol: str | None


def _extract_token(request: Request, *, accept_goog: bool = False) -> str:
    """Read the signed proxy grant from the caller's auth header."""
    if accept_goog and (goog := request.headers.get("x-goog-api-key")):
        return goog
    return request.headers.get("x-api-key") or request.headers.get(
        "authorization", ""
    ).removeprefix("Bearer ")


def _parse_gemini_action(request: Request, model_action: str) -> tuple[str, str]:
    """Validate and split one native Gemini `{model}:{action}` path segment."""
    raw_path = request.scope.get("raw_path")
    if isinstance(raw_path, bytes):
        lowered = raw_path.decode("latin-1").lower()
    elif isinstance(raw_path, str):
        lowered = raw_path.lower()
    else:
        lowered = ""
    if (
        any(trick in lowered for trick in _ENCODED_PATH_TRICKS)
        or ".." in lowered
        or "\\" in lowered
    ):
        raise HTTPException(404)
    if "/" in model_action or "\\" in model_action or ".." in model_action:
        raise HTTPException(404)
    model, sep, action = model_action.partition(":")
    if (
        sep != ":"
        or action not in _GEMINI_NATIVE_ACTIONS
        or not GEMINI_MODEL_SLUG_RE.fullmatch(model)
    ):
        raise HTTPException(404)
    return model, action


def _token_claims_team(token: str) -> bool:
    """Pre-filter unverified JWT shape so junk tokens never read public secrets."""
    try:
        claims = jwt.decode(
            token,
            options={
                "verify_signature": False,
                "verify_aud": False,
                "verify_iss": False,
                "verify_exp": False,
            },
        )
        raw = json.loads(claims.get("sub", ""))
    except (jwt.PyJWTError, ValueError, TypeError):
        return False
    return isinstance(raw, dict) and raw.get("kind") == "team"


@router.post("/{credential_id}/v1/{operation:path}")
async def cli_tailnet(
    request: Request,
    session: DbSession,
    services: CoreServices,
    credential_id: UUID,
    operation: str,
) -> Response:
    """Carry the CLI's HTTP request unchanged across its owner's private network."""
    key = _extract_token(request)
    if not key:
        raise HTTPException(401)
    return await _relay(request, session, services, credential_id, operation, key)


@router.post("/{credential_id}/v1beta/models/{model_action:path}")
async def cli_gemini(
    request: Request,
    session: DbSession,
    services: CoreServices,
    credential_id: UUID,
    model_action: str,
) -> Response:
    """Relay one native Gemini model action for an authorized team proxy grant."""
    if any(
        name.lower() not in _GEMINI_ALLOWED_QUERY_KEYS for name in request.query_params
    ):
        raise HTTPException(403)
    model, action = _parse_gemini_action(request, model_action)
    key = _extract_token(request, accept_goog=True)
    if not key:
        raise HTTPException(401)
    return await _relay_request(
        request,
        session,
        services,
        credential_id,
        surface="gemini",
        operation=action,
        signature=key,
        url_model=model,
    )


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


def _check_model(fd: int, models: set[str] | frozenset[str]) -> str:
    """Inspect one top-level model in the original bytes, including escaped names."""
    depth = 0
    found: str | None = None
    field = False
    previous = b""
    # One Unicode scalar occupies at most two JSON \u escapes plus quotes.
    longest = 12 * max(map(len, set(models) | {"model"})) + 2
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


def _check_gemini_body(fd: int, model: str) -> str:
    """Require one plain JSON object for Gemini, rejecting mismatched model fields."""
    depth = 0
    found: str | None = None
    field = False
    previous = b""
    allowed = {model, f"models/{model}"}
    longest = 12 * max(map(len, allowed | {"model"})) + 2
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
                    if value not in allowed:
                        raise ValueError("other model")
                    found = value
            if token in (b"{", b"["):
                if not depth and previous:
                    raise ValueError("multiple objects")
                depth += 1
            elif token in (b"}", b"]"):
                depth -= 1
            previous = token
    if depth or not previous:
        raise ValueError("invalid JSON object")
    return model


async def _authorize_team(
    session: DbSession,
    row: UserCredential,
    use: ProxyUse,
    *,
    surface: str,
    operation: str | None,
    url_model: str | None,
) -> _AuthorizedGrant:
    """Verify active attempt, seat or judge binding, exact model and protocol."""
    job_id, generation, exact_model, role, seat, channel, protocol = (
        validate_team_proxy_use(use, provider=row.provider)
    )
    if not row.tailnet_id:
        validate_public_base_url(row.proxy_url or "")
    if operation is not None:
        if surface == "v1":
            if operation not in _TEAM_V1_PROTOCOL_OPERATIONS.get(protocol, ()):
                raise HTTPException(403)
        elif surface == "gemini":
            if (
                protocol != "gemini"
                or operation not in _GEMINI_NATIVE_ACTIONS
                or url_model != exact_model
            ):
                raise HTTPException(403)
        else:
            raise HTTPException(403)
    job = await session.get(
        JobSubmission, job_id, populate_existing=True, options=[raiseload("*")]
    )
    if (
        not job
        or job.status != RunStatus.RUNNING
        or job.cancel_requested_at
        or job.workflow_run_id != generation
        or job.submitted_by != row.user_id
    ):
        raise HTTPException(403)
    if role == CredentialRole.AGENT.value:
        assert seat is not None
        seat_row = await session.get(
            JobSeatCredential, (job_id, seat), populate_existing=True
        )
        if (
            not seat_row
            or seat_row.credential_id != row.credential_id
            or not isinstance(seat_row.binding, Mapping)
        ):
            raise HTTPException(403)
        bound_provider, bound_harness, bound_model, bound_protocol = (
            validate_team_proxy_binding(seat_row.binding, provider=row.provider)
        )
        bound_channel, _ = team_proxy_channel_for(
            bound_harness, bound_protocol, provider=bound_provider
        )
        if (bound_model, bound_protocol, bound_channel) != (
            exact_model,
            protocol,
            channel,
        ):
            raise HTTPException(403)
    else:
        judge_row = await session.get(
            JobCredential, (job_id, CredentialRole.JUDGE), populate_existing=True
        )
        if not judge_row or judge_row.credential_id != row.credential_id:
            raise HTTPException(403)
        env_rows = await session.scalars(
            sa.select(JobEnv)
            .execution_options(populate_existing=True)
            .where(JobEnv.job_id == job_id)
        )
        env_map = {item.name: item.value for item in env_rows}
        selector = env_map.get("REWARDKIT_JUDGE")
        requested = env_map.get("REWARDKIT_MODEL")
        judge_provider = judge_provider_for_selector(selector)
        if (
            not selector
            or not requested
            or not judge_provider
            or not judge_provider.harness
            or not judge_provider.serves(ModelSurface.JUDGE)
        ):
            raise HTTPException(403)
        if protocol == "gemini":
            if (
                row.provider not in GEMINI_NATIVE_PROVIDERS
                or judge_provider.harness not in GEMINI_NATIVE_HARNESSES
                or channel != GEMINI_NATIVE_CHANNEL_NAME
                or requested not in {exact_model, f"gemini-api://{exact_model}"}
            ):
                raise HTTPException(403)
        else:
            if judge_provider.credential_provider is not row.provider:
                raise HTTPException(403)
            expected_channel, _ = team_proxy_channel_for(
                judge_provider.harness, protocol, provider=row.provider
            )
            if expected_channel != channel or requested not in {
                exact_model,
                f"{row.provider.value}/{exact_model}",
            }:
                raise HTTPException(403)
    return _AuthorizedGrant(
        models=frozenset({exact_model}), team=True, protocol=protocol
    )


async def _authorize_grant(
    session: DbSession,
    row: UserCredential,
    key: str,
    token: str,
    *,
    surface: str = "v1",
    operation: str | None = None,
    url_model: str | None = None,
) -> _AuthorizedGrant:
    """Verify the signed grant against the current credential and active launch."""
    try:
        claims = signed_tokens.verified(
            token, proxy_signing_key(row, key), "cli-proxy", ["sub", "jti"]
        )
        raw = json.loads(claims["sub"])
        if not isinstance(raw, dict):
            raise TypeError("invalid grant payload")
        use = ProxyUse(**raw)
        if use.kind == "team":
            return await _authorize_team(
                session,
                row,
                use,
                surface=surface,
                operation=operation,
                url_model=url_model,
            )
        if surface != "v1" or not row.tailnet_id:
            raise HTTPException(403)
        if not await _active(session, use):
            raise HTTPException(403)
        # A refresh changes future choices. A CLI agent or judge left to its
        # default uses the saved list. Explicit selections stay pinned to the grant.
        allowed = {name.rsplit("/", 1)[-1] for name in use.models} or set(
            row.proxy_models or ()
        )
        return _AuthorizedGrant(models=frozenset(allowed), team=False, protocol=None)
    except (
        jwt.PyJWTError,
        CredentialShapeRejected,
        ValueError,
        TypeError,
        RecursionError,
    ):
        raise HTTPException(403) from None


async def _authorize(
    session: DbSession, row: UserCredential, key: str, token: str
) -> set[str]:
    """Verify the grant against the current credential and execution."""
    grant = await _authorize_grant(session, row, key, token)
    return set(grant.models)


@asynccontextmanager
async def _request_content(
    request: Request,
    session: DbSession,
    row: UserCredential,
    key: str,
    token: str,
    *,
    surface: str = "v1",
    operation: str | None = None,
    url_model: str | None = None,
) -> AsyncIterator[tuple[str, AsyncIterator[bytes]]]:
    """Spool the CLI request privately and replay it after model validation."""
    grant = await _authorize_grant(
        session,
        row,
        key,
        token,
        surface=surface,
        operation=operation,
        url_model=url_model,
    )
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
            if surface == "gemini":
                assert url_model is not None
                model = await anyio.to_thread.run_sync(
                    _check_gemini_body, body.wrapped.fileno(), url_model
                )
            else:
                model = await anyio.to_thread.run_sync(
                    _check_model, body.wrapped.fileno(), grant.models
                )
        except (ValueError, TypeError):
            raise HTTPException(403) from None

        async def chunks() -> AsyncIterator[bytes]:
            """Replay the original request in bounded reads."""
            while chunk := await body.read(STREAM_CHUNK_BYTES):
                yield chunk
            await body.aclose()

        yield model, chunks()


@asynccontextmanager
async def public_transport(
    base_url: str, upstream_path: str
) -> AsyncIterator[tuple[httpx.AsyncHTTPTransport, str, str, str]]:
    """Pin a public HTTPS proxy hop to its checked IP while keeping Host and SNI."""
    try:
        validated = validate_public_base_url(base_url)
    except ValueError as exc:
        raise CredentialShapeRejected(str(exc)) from None
    resolved_ip = await public_address(validated)
    parsed = urlsplit(validated)
    host = parsed.hostname or ""
    address = f"[{resolved_ip}]" if ":" in resolved_ip else resolved_ip
    netloc = f"{address}:{parsed.port}" if parsed.port else address
    pinned = urlunsplit((parsed.scheme, netloc, parsed.path + upstream_path, "", ""))
    transport = httpx.AsyncHTTPTransport(trust_env=False)
    try:
        yield transport, pinned, parsed.netloc, host
    finally:
        await transport.aclose()


async def _relay(
    request: Request,
    session: DbSession,
    services: CoreServices,
    credential_id: UUID,
    operation: str,
    signature: str,
) -> Response:
    """Resolve one private or mediated team v1 connection and stream its reply."""
    if operation not in _V1_OPERATIONS:
        raise HTTPException(404)
    return await _relay_request(
        request,
        session,
        services,
        credential_id,
        surface="v1",
        operation=operation,
        signature=signature,
    )


async def _relay_request(
    request: Request,
    session: DbSession,
    services: CoreServices,
    credential_id: UUID,
    *,
    surface: str,
    operation: str,
    signature: str,
    url_model: str | None = None,
) -> Response:
    """Resolve one proxy connection and hold its lease until the response closes."""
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
    if not row or not row.proxy_url:
        raise HTTPException(403)
    if not row.tailnet_id and not _token_claims_team(signature):
        raise HTTPException(403)
    stack = AsyncExitStack()
    try:
        key = await services.secrets.get(row.secret_ref)
        model, content = await stack.enter_async_context(
            _request_content(
                request,
                session,
                row,
                key,
                signature,
                surface=surface,
                operation=operation,
                url_model=url_model,
            )
        )
        # A slow upload can outlive the launch, credential or signed review order.
        current = await session.scalar(credential)
        if current is None or not current.proxy_url:
            raise HTTPException(403)
        key = await services.secrets.get(current.secret_ref)
        grant = await _authorize_grant(
            session,
            current,
            key,
            signature,
            surface=surface,
            operation=operation,
            url_model=url_model,
        )
        if model not in grant.models:
            raise HTTPException(403)
        if grant.team and any(
            name.lower() in _CREDENTIAL_QUERY_KEYS for name in request.query_params
        ):
            raise HTTPException(403)
        url, network, owner = current.proxy_url, current.tailnet_id, current.user_id
        auth = None
        if network is not None:
            auth = await tailnet_key(session, services.secrets, owner, network)
            if not auth:
                raise HTTPException(403)
        elif not grant.team:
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
        k: v for k, v in request.headers.items() if k.lower() in _FORWARDED_HEADERS
    }
    # The peer must read the same plain JSON bytes that supplied the model.
    headers["content-type"] = "application/json"
    headers["accept-encoding"] = "identity"
    if surface == "gemini":
        headers["x-goog-api-key"] = key
        upstream_path = f"/v1beta/models/{model}:{operation}"
    elif operation in {"messages", "messages/count_tokens"}:
        headers["x-api-key"] = key
        headers.setdefault("anthropic-version", "2023-06-01")
        upstream_path = "/v1/" + operation
    else:
        headers["authorization"] = "Bearer " + key
        upstream_path = "/v1/" + operation
    try:
        if network is not None:
            assert auth is not None
            pool = await stack.enter_async_context(
                peer_transport(network, auth.secret, url)
            )
            client = httpx.AsyncClient(transport=pool, timeout=600, trust_env=False)
            reply = await stack.enter_async_context(
                client.stream(
                    "POST",
                    url + upstream_path,
                    headers=headers,
                    params=str(request.query_params),
                    content=content,
                )
            )
        else:
            pool, pinned_url, host_header, sni_host = await stack.enter_async_context(
                public_transport(url, upstream_path)
            )
            headers["host"] = host_header
            client = httpx.AsyncClient(
                transport=pool, timeout=600, trust_env=False, follow_redirects=False
            )
            upstream_req = client.build_request(
                "POST",
                pinned_url,
                headers=headers,
                params=str(request.query_params),
                content=content,
            )
            upstream_req.extensions["sni_hostname"] = sni_host
            reply = await client.send(upstream_req, stream=True)
            stack.push_async_callback(reply.aclose)
        if (
            reply.is_redirect
            or reply.headers.get("content-encoding", "identity").strip().lower()
            != "identity"
        ):
            raise HTTPException(502)
    except BaseException as exc:
        await stack.aclose()
        if isinstance(exc, (httpx.HTTPError, CredentialShapeRejected)):
            detail = (
                "Tailscale proxy unavailable"
                if network is not None
                else "CLI proxy unavailable"
            )
            raise HTTPException(502, detail) from None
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
