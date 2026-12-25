"""Stream a CLI request through its saved private network."""

from __future__ import annotations

import errno
import json
import mmap
import os
import re
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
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
    RefinementJob,
    TaskQaSession,
    UserCredential,
)
from ge_api.deps import CoreServices, DbSession
from ge_api.services import signed_tokens
from ge_api.services.api_proxy import (
    GEMINI_MODEL_SLUG_RE,
    PROXY_MODEL_SLUG_RE,
    ProxyUse,
    proxy_signing_key,
    public_address,
    team_proxy_channel_for,
    validate_team_proxy_binding,
    validate_team_proxy_use,
)
from ge_api.services.refinement_jobs import access_ends
from ge_api.services.tailnets import peer_transport, tailnet_key
from ge_cli_core.models.job_env import judge_provider_for_selector
from ge_cli_core.models.model_providers import (
    MODEL_PROVIDERS,
    PROXY_PROVIDERS,
    ModelSurface,
)
from ge_core.adapters.litellm_proxy import BYOK_MODEL_NAME_LENGTH
from ge_core.gcp_batch.start_sh import START_SH_KEY
from ge_core.models.credential import (
    CredentialKind,
    CredentialRole,
    CredentialShapeRejected,
)
from ge_core.models.self_hosted import validate_public_base_url
from ge_core.ports.runner import RunStatus
from ge_core.ports.secrets import SecretNotFound
from ge_core.process_logging import info_line
from ge_core.storage_stream import STREAM_CHUNK_BYTES

logger = info_line(__name__)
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

    #: None opens every model the proxy serves.
    models: frozenset[str] | None
    team: bool
    protocol: str | None
    use: ProxyUse

    def opens(self, model: str) -> bool:
        """Whether the grant covers this one named model."""
        return self.models is None or model in self.models


def _reason(exc: Exception) -> str:
    """Our own fixed text, or only the type of an error that may quote its input."""
    fixed = type(exc) in (ValueError, CredentialShapeRejected)
    return str(exc) if fixed else type(exc).__name__


def _refused(
    check: str,
    *,
    credential: UUID | None = None,
    use: ProxyUse | None = None,
    operation: str | None = None,
    reason: Exception | None = None,
) -> HTTPException:
    """Log the check that refused a relay call, never its key, and answer a plain 403.
    INFO, as 1,369 refusals in one hour (2026-12-19) would set off the warning alert."""
    facts = {
        "credential": credential,
        "operation": operation,
        "kind": use and use.kind,
        "subject": use and use.subject,
        "seat": use and use.seat,
        "issued": use and ",".join(use.models),
        "reason": reason and _reason(reason),
    }
    shown = " ".join(f"{name}={value}" for name, value in facts.items() if value)
    logger.info("cli proxy refused: check=%s %s", check, shown)
    return HTTPException(403)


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


def _request_query_keys(request: Request) -> Iterable[str]:
    """Read query parameter names without failing on minimal test scopes."""
    scope = getattr(request, "scope", None)
    if isinstance(scope, Mapping) and "query_string" not in scope:
        return ()
    params = getattr(request, "query_params", None)
    return params if params is not None else ()


def _check_query_params(query_keys: Iterable[str], *, surface: str, team: bool) -> None:
    """Enforce allowed query parameters before and after upload spooling."""
    if surface == "gemini":
        if any(name.lower() not in _GEMINI_ALLOWED_QUERY_KEYS for name in query_keys):
            raise _refused(f"query parameter on {surface}")
    elif team and any(name.lower() in _CREDENTIAL_QUERY_KEYS for name in query_keys):
        raise _refused(f"query parameter on {surface}")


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
    """Relay one native Gemini model action for an authorized proxy grant."""
    _check_query_params(_request_query_keys(request), surface="gemini", team=True)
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


@router.get("/{credential_id}/v1/models")
async def cli_models(
    request: Request, session: DbSession, services: CoreServices, credential_id: UUID
) -> Response:
    """Pass on the proxy's model list, for the key of a start.sh run alone."""
    key = _extract_token(request)
    if not key:
        raise HTTPException(401)
    return await _relay_request(
        request,
        session,
        services,
        credential_id,
        surface="models",
        operation="models",
        signature=key,
    )


async def _active(session: DbSession, use: ProxyUse) -> bool:
    """Authorize only the live execution named by the signed grant."""
    if use.kind == "review":
        return True
    identifier = UUID(use.subject)
    if use.kind in ("job", "start_sh"):
        job = await session.get(
            JobSubmission, identifier, populate_existing=True, options=[raiseload("*")]
        )
        return bool(
            job
            and job.status == RunStatus.RUNNING
            and not job.cancel_requested_at
            and job.workflow_run_id == use.generation
            and (use.kind == "job" or START_SH_KEY in job.harbor_job_config)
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
    # The grant works until the job ends, as its gateway key does: a suspended account
    # or a disconnected repository does not end it (TM-40).
    if use.kind == "refinement":
        refining = await session.get(RefinementJob, identifier, populate_existing=True)
        return bool(
            refining
            and refining.ended_at is None
            and access_ends(refining) > datetime.now(UTC)
        )
    return False


# Skip escaped characters and strings without copying prompt or tool payloads.
_TOKEN = re.compile(rb'"[^"\\]*+(?:\\.[^"\\]*+)*+"|[{}\[\],:]')


@dataclass(frozen=True)
class _SentModel:
    """The top-level model of one body, its place there and the effort beside it."""

    name: str
    start: int
    end: int
    effort: str | None = None


def _plain_model(name: str) -> bool:
    """Whether *name* is shaped like a model's, with a vendor's in front or without."""
    return ".." not in name and all(map(PROXY_MODEL_SLUG_RE.fullmatch, name.split("/")))


def _scan_top_level_model(
    fd: int, models: Iterable[str] | None, *, required: bool
) -> _SentModel | None:
    """Validate one plain JSON object and its optional or required top-level model,
    which is one of *models*, or with None any plain name."""
    known = None if models is None else frozenset(models)
    depth = 0
    found: _SentModel | None = None
    effort: str | None = None
    field = False
    beside = False
    previous = b""
    root_end = -1
    # Review finding (#4745, refuse a name over 500 characters) shown invalid: 500 is
    # our own gateway's row, which a start.sh key's call never reaches. The person's
    # proxy answers a name it does not know. A refusal is a cap with no incident.
    # One Unicode scalar occupies at most two JSON \u escapes plus quotes.
    longest = 2 + 12 * (
        BYOK_MODEL_NAME_LENGTH
        if known is None
        else max(map(len, known | {"reasoning_effort"}))
    )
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
                    beside = value == "reasoning_effort"
                    field = value is not None and value.casefold() == "model"
                    if field and (value != "model" or found is not None):
                        raise ValueError("ambiguous model field")
                elif previous == b":" and field:
                    if value is None or not (
                        _plain_model(value) if known is None else value in known
                    ):
                        # Never the sent name: a key can stand where the model goes.
                        raise ValueError("other model")
                    found = _SentModel(value, start, end)
                elif previous == b":" and beside:
                    effort = value
            if token in (b"{", b"["):
                if not depth and previous:
                    raise ValueError("multiple objects")
                depth += 1
            elif token in (b"}", b"]"):
                depth -= 1
                if depth < 0:
                    raise ValueError("unbalanced JSON object")
                if depth == 0 and token == b"}":
                    root_end = end
            previous = token
        if depth or root_end < 0:
            raise ValueError("invalid JSON object")
        if not re.fullmatch(rb"[ \t\r\n]*", data[root_end:]):
            raise ValueError("trailing data after JSON object")
    if required and found is None:
        raise ValueError("missing model")
    return replace(found, effort=effort) if found else None


def _check_model(
    fd: int, models: frozenset[str] | None, levels: str | None
) -> tuple[str, _SentModel]:
    """The issued model a body asks for, and its name as sent. A CLI whose names end in
    a level (*levels*) leaves it off: agy asks for `gemini-4-neon` at `high`."""
    if models is None:
        any_model = _scan_top_level_model(fd, None, required=True)
        assert any_model is not None
        return any_model.name, any_model
    stands_for = {model: [model] for model in models}
    # Review finding shown invalid (STA-1563): any last part counts, not only a level
    # the pattern knows, as agy leaves off `-xhigh` too. Nothing else opens by it: the
    # name that goes out is always an issued one.
    for model in models if levels else ():
        short = model.rpartition("-")[0]
        if short and short not in models:
            stands_for.setdefault(short, []).append(model)
    sent = _scan_top_level_model(fd, stands_for, required=True)
    assert sent is not None
    issued = stands_for[sent.name]
    if len(issued) > 1 and sent.effort:
        issued = [model for model in issued if model == f"{sent.name}-{sent.effort}"]
    elif len(issued) > 1:
        # agy drops a level it cannot send (`-xhigh`), which the pattern does not know.
        issued = [model for model in issued if not re.search(levels or "", model)]
    if len(issued) != 1:
        raise ValueError("the level does not settle which model")
    return issued[0], sent


def _check_gemini_body(fd: int, model: str) -> str:
    """Require one plain JSON object for Gemini, rejecting mismatched model fields."""
    _scan_top_level_model(fd, {model, f"models/{model}"}, required=False)
    return model


async def _authorize_team(
    session: DbSession,
    row: UserCredential,
    use: ProxyUse,
    *,
    surface: str,
    operation: str | None,
    url_model: str | None,
    query_keys: Iterable[str] = (),
) -> _AuthorizedGrant:
    """Verify active attempt, seat or judge binding, exact model and protocol."""
    job_id, generation, exact_model, role, seat, channel, protocol = (
        validate_team_proxy_use(use, provider=row.provider)
    )
    refused = partial(
        _refused, credential=row.credential_id, use=use, operation=operation
    )
    _check_query_params(query_keys, surface=surface, team=True)
    if not row.tailnet_id:
        validate_public_base_url(row.proxy_url or "")
    if operation is not None:
        if surface == "v1":
            if operation not in _TEAM_V1_PROTOCOL_OPERATIONS.get(protocol, ()):
                raise refused("operation of the protocol")
        elif surface == "gemini":
            if (
                protocol != "gemini"
                or operation not in _GEMINI_NATIVE_ACTIONS
                or url_model != exact_model
            ):
                raise refused("model or action in the URL")
        else:
            raise refused("surface")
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
        raise refused("running job")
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
            raise refused("seat credential")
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
            raise refused("seat binding")
    else:
        judge_row = await session.get(
            JobCredential, (job_id, CredentialRole.JUDGE), populate_existing=True
        )
        if not judge_row or judge_row.credential_id != row.credential_id:
            raise refused("judge credential")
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
            or judge_provider.credential_provider is not row.provider
        ):
            raise refused("judge selector")
        expected_channel, _ = team_proxy_channel_for(
            judge_provider.harness, protocol, provider=row.provider
        )
        allowed_requested = (
            {exact_model, f"gemini-api://{exact_model}"}
            if protocol == "gemini"
            else {exact_model, f"{row.provider.value}/{exact_model}"}
        )
        if expected_channel != channel or requested not in allowed_requested:
            raise refused("judge model or channel")
    return _AuthorizedGrant(
        models=frozenset({exact_model}), team=True, protocol=protocol, use=use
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
    query_keys: Iterable[str] = (),
) -> _AuthorizedGrant:
    """Verify the signed grant against the current credential and active launch."""
    use: ProxyUse | None = None
    refused = partial(_refused, credential=row.credential_id, operation=operation)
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
                query_keys=query_keys,
            )
        if not row.tailnet_id:
            raise refused("private call", use=use)
        if not await _active(session, use):
            raise refused("active launch", use=use)
        if use.kind == "start_sh":
            # Review finding (#4745, keep a model list) not built: the launcher picks
            # each seat's model, as on a public proxy's own key. A VM that can read this
            # key in another job's secret reads every login there (TM-27, accepted until
            # ADR-0036 step 3), and this key ends with its run.
            return _AuthorizedGrant(models=None, team=False, protocol=None, use=use)
        if surface == "models":
            raise refused("model list", use=use)
        # A refresh changes future choices. A CLI agent or judge left to its
        # default uses the saved list. Explicit selections stay pinned to the grant.
        allowed = {name.rsplit("/", 1)[-1] for name in use.models} or set(
            row.proxy_models or ()
        )
        if url_model is not None and url_model not in allowed:
            raise refused("model in the URL", use=use)
        return _AuthorizedGrant(
            models=frozenset(allowed), team=False, protocol=None, use=use
        )
    except (
        jwt.PyJWTError,
        CredentialShapeRejected,
        ValueError,
        TypeError,
        RecursionError,
    ) as exc:
        raise refused("grant", use=use, reason=exc) from None


async def _authorize(
    session: DbSession, row: UserCredential, key: str, token: str
) -> set[str]:
    """Verify the grant against the current credential and execution."""
    grant = await _authorize_grant(session, row, key, token)
    return set(grant.models or ())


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
) -> AsyncIterator[tuple[str | None, AsyncIterator[bytes] | None]]:
    """Spool the CLI request privately and replay it after model validation. Asking for
    the model list has neither a model nor a body."""
    grant = await _authorize_grant(
        session,
        row,
        key,
        token,
        surface=surface,
        operation=operation,
        url_model=url_model,
        query_keys=_request_query_keys(request),
    )
    if surface == "models":
        yield None, None
        return
    await session.commit()  # Release the database connection during the upload.
    # The model may follow the entire prompt. Keep those bytes off the heap
    # until the complete object has been checked, then close on request delivery.
    async with anyio.TemporaryFile(
        mode="w+b", dir=os.getenv("GE_CLI_PROXY_SPOOL")
    ) as body:
        async for chunk in request.stream():
            await body.write(chunk)
        await body.seek(0)
        sent: _SentModel | None = None
        cli = PROXY_PROVIDERS.get(row.provider)
        try:
            if surface == "gemini":
                assert url_model is not None
                model = await anyio.to_thread.run_sync(
                    _check_gemini_body, body.wrapped.fileno(), url_model
                )
            else:
                model, sent = await anyio.to_thread.run_sync(
                    _check_model,
                    body.wrapped.fileno(),
                    grant.models,
                    cli and MODEL_PROVIDERS[cli[0]].effort_suffix_pattern,
                )
        except (ValueError, TypeError) as exc:
            raise _refused(
                "model in the body",
                credential=row.credential_id,
                use=grant.use,
                operation=operation,
                reason=exc,
            ) from None

        async def chunks() -> AsyncIterator[bytes]:
            """Replay the body in bounded reads, with the issued model's name."""
            if sent is not None and sent.name != model:
                left = sent.start
                while chunk := await body.read(min(STREAM_CHUNK_BYTES, left)):
                    left -= len(chunk)
                    yield chunk
                yield json.dumps(model).encode()
                await body.seek(sent.end)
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
    refused = partial(_refused, credential=credential_id, operation=operation)
    row = await session.scalar(credential)
    if not row or not row.proxy_url:
        raise refused("saved proxy key")
    if not row.tailnet_id and not _token_claims_team(signature):
        raise refused("team grant on a public proxy")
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
            raise refused("saved proxy key after the upload")
        key = await services.secrets.get(current.secret_ref)
        grant = await _authorize_grant(
            session,
            current,
            key,
            signature,
            surface=surface,
            operation=operation,
            url_model=url_model,
            query_keys=_request_query_keys(request),
        )
        if model is not None and not grant.opens(model):
            raise refused("model after the upload", use=grant.use)
        url, network, owner = current.proxy_url, current.tailnet_id, current.user_id
        auth = None
        if network is not None:
            auth = await tailnet_key(session, services.secrets, owner, network)
            if not auth:
                raise refused("private network key", use=grant.use)
        elif not grant.team:
            raise refused("team grant on a public proxy", use=grant.use)
        await session.commit()
    except BaseException as exc:
        await stack.aclose()
        if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
            raise HTTPException(
                507, "Private CLI proxy upload storage is full."
            ) from None
        if isinstance(exc, (CredentialShapeRejected, SecretNotFound)):
            raise refused("stored key or network", reason=exc) from None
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
                    "GET" if surface == "models" else "POST",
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
