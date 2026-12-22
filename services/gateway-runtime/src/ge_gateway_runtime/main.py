from __future__ import annotations

import hashlib
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from typing import Protocol, cast

import httpx
import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from ge_cloud_run_identity import CloudRunIdentityTokenProvider

TokenProvider = Callable[[], Awaitable[str]]

_ALLOWED_EXACT: Mapping[str, frozenset[str]] = {
    "/chat/completions": frozenset({"POST"}),
    "/completions": frozenset({"POST"}),
    "/embeddings": frozenset({"POST"}),
    "/responses": frozenset({"POST"}),
    "/responses/compact": frozenset({"POST"}),
    "/v1/chat/completions": frozenset({"POST"}),
    "/v1/completions": frozenset({"POST"}),
    "/v1/embeddings": frozenset({"POST"}),
    "/v1/messages": frozenset({"POST"}),
    "/v1/messages/count_tokens": frozenset({"POST"}),
    "/v1/models": frozenset({"GET"}),
    "/v1/responses": frozenset({"POST"}),
    "/v1/responses/compact": frozenset({"POST"}),
}
#: Routes served only after `/k/<saved key name>`, so a job's key gains none of them.
_NAMED_ONLY_EXACT: Mapping[str, frozenset[str]] = {
    # LiteLLM's decisions route in the format OpenRouter's Jev takes and answers.
    "/v1/systemone": frozenset({"POST"}),
}
_ALLOWED_MODEL_PREFIXES = ("/v1/models/",)
_UPSTREAM_TIMEOUT = httpx.Timeout(
    connect=10.0,
    read=None,
    write=30.0,
    pool=10.0,
)
_FORWARDED_REQUEST_HEADERS = frozenset(
    {
        "accept",
        "anthropic-beta",
        "anthropic-version",
        "authorization",
        "baggage",
        "content-encoding",
        "content-type",
        "openai-beta",
        "openai-organization",
        "openai-project",
        # Session and agent ids a call record groups by (Claude Code, Codex, W3C trace).
        "session-id",
        "thread-id",
        "traceparent",
        "user-agent",
        "x-api-key",
        "x-claude-code-agent-id",
        "x-claude-code-parent-agent-id",
        "x-claude-code-session-id",
        "x-request-id",
        "x-session-id",
    }
)
_FORWARDED_RESPONSE_HEADERS = frozenset(
    {
        "cache-control",
        "content-type",
        "openai-organization",
        "openai-processing-ms",
        "openai-version",
        "retry-after",
        "x-request-id",
    }
)
#: How an SE key starts; pinned to `ge_core.models.saved_key_routes` by a test, because
#: this service has no ge-core. A wrong match only reaches LiteLLM's allowlist.
_SE_KEY_PREFIX = "ge-sk-"
#: `/k/<saved key name>/<rest>`: the name picks which saved key pays.
_NAMED_ROUTE = re.compile(r"/k/([a-z0-9_]+)(/.*)")
#: Levels the address may end in, pinned to ge-core's `URL_REASONING_LEVELS` by a test.
_REASONING_LEVELS = frozenset(
    {"none", "minimal", "low", "medium", "high", "xhigh", "max"}
)
#: One segment of a model name as providers list them (`deepseek-v4:free`, `gpt-6.1`).
_MODEL_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@-]*")
#: Routes longest first, so `/v1/chat/completions` wins over `/chat/completions`.
_ROUTES_BY_LENGTH = sorted(
    {**_ALLOWED_EXACT, **_NAMED_ONLY_EXACT}, key=len, reverse=True
)


class _AsyncHttpClient(Protocol):
    def build_request(self, *args: object, **kwargs: object) -> httpx.Request: ...

    async def send(
        self, request: httpx.Request, *, stream: bool = False
    ) -> httpx.Response: ...


def runtime_route_allowed(method: str, path: str, *, named: bool = False) -> bool:
    """Return whether one normalized request is part of the runtime contract, which a
    `/k/<name>` address (*named*) widens by the named-only routes."""
    if (
        "\\" in path
        or "//" in path
        or any(segment in {".", ".."} for segment in path.split("/"))
    ):
        return False
    normalized_method = method.upper()
    exact_methods = _ALLOWED_EXACT.get(path)
    if exact_methods is None and named:
        exact_methods = _NAMED_ONLY_EXACT.get(path)
    if exact_methods is not None:
        return normalized_method in exact_methods
    return normalized_method == "GET" and any(
        path.startswith(prefix) and len(path) > len(prefix)
        for prefix in _ALLOWED_MODEL_PREFIXES
    )


def _forwarded_headers(
    source: Mapping[str, str], *, allowed: frozenset[str]
) -> dict[str, str]:
    return {name: value for name, value in source.items() if name.lower() in allowed}


def _presented_key(headers: Mapping[str, str]) -> str | None:
    """The key a caller sent, from either header the inference routes accept."""
    bearer = headers.get("authorization", "")
    # The scheme is case-insensitive. Stripping only "Bearer " would hash a
    # lowercase scheme into a second session id for the same key.
    return (
        bearer[7:].strip()
        if bearer.lower().startswith("bearer ")
        else headers.get("x-api-key")
    )


def _session_id(headers: Mapping[str, str]) -> str | None:
    """A stable per-job id from the job's virtual key, never the key itself."""
    key = _presented_key(headers)
    return "ge-" + hashlib.sha256(key.encode()).hexdigest()[:40] if key else None


def _se_key_digest(purpose: str, key: str) -> str:
    """One value derived from an SE key; `purpose` keeps the values unrelated."""
    return hashlib.sha256(f"{purpose}:{key}".encode()).hexdigest()


def _as_litellm_key(headers: dict[str, str], key: str) -> None:
    """Put the key LiteLLM knows in place of the SE key, in whichever header held it."""
    internal = f"sk-ge-se-{_se_key_digest('bearer', key)}"
    if "authorization" in headers:
        headers["authorization"] = f"Bearer {internal}"
    if "x-api-key" in headers:
        headers["x-api-key"] = internal


def _named_parts(rest: str) -> tuple[str, str | None, str | None] | None:
    """`[/<model>][/<level>]<route>` as (route, model, level); None when no route
    LiteLLM serves ends it or a model segment is not a name a provider lists."""
    if rest.startswith(_ALLOWED_MODEL_PREFIXES):
        return rest, None, None
    route = next((r for r in _ROUTES_BY_LENGTH if rest.endswith(r)), None)
    if route is None:
        return None
    named = rest[: -len(route)]
    segments = named[1:].split("/") if named else []
    if named and not named.startswith("/"):
        return None
    level = segments.pop() if segments and segments[-1] in _REASONING_LEVELS else None
    if not all(_MODEL_SEGMENT.fullmatch(segment) for segment in segments):
        return None
    return route, "/".join(segments) or None, level


async def _stream_and_close(response: httpx.Response) -> AsyncIterator[bytes]:
    try:
        async for chunk in response.aiter_bytes():
            yield chunk
    finally:
        await response.aclose()


def create_app(
    *,
    upstream_base_url: str | None = None,
    upstream_audience: str | None = None,
    token_provider: TokenProvider | None = None,
    http: _AsyncHttpClient | None = None,
) -> FastAPI:
    configured_upstream = (
        upstream_base_url
        if upstream_base_url is not None
        else os.environ.get("GE_GATEWAY_UPSTREAM_URL", "")
    )
    upstream = configured_upstream.rstrip("/")
    audience = upstream_audience or os.environ.get("GE_GATEWAY_UPSTREAM_AUDIENCE")
    if not upstream:
        raise RuntimeError("GE_GATEWAY_UPSTREAM_URL is required")
    parsed = httpx.URL(upstream)
    if (
        parsed.scheme != "https"
        or not parsed.host
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise RuntimeError("gateway upstream must be a bare HTTPS origin")
    identity = token_provider or (
        CloudRunIdentityTokenProvider(audience) if audience else None
    )
    if identity is None:
        raise RuntimeError("GE_GATEWAY_UPSTREAM_AUDIENCE is required")
    if http is None:
        new_client = httpx.AsyncClient(timeout=_UPSTREAM_TIMEOUT)
        owned_client: httpx.AsyncClient | None = new_client
        client: _AsyncHttpClient = cast(_AsyncHttpClient, new_client)
    else:
        owned_client = None
        client = http

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        if owned_client is not None:
            await owned_client.aclose()

    app = FastAPI(
        title="GE gateway runtime",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    @app.get("/healthz", include_in_schema=False)
    async def health() -> JSONResponse:
        return JSONResponse({"status": "ok"})

    @app.api_route(
        "/{runtime_path:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
        include_in_schema=False,
    )
    async def proxy(request: Request, runtime_path: str) -> Response:
        """Proxy one allowed inference call and attach a per-job session id."""
        request_path = f"/{runtime_path}"
        named = _NAMED_ROUTE.fullmatch(request_path)
        parts = _named_parts(named[2]) if named else None
        if named and parts is None:
            return JSONResponse({"detail": "Not found"}, status_code=404)
        if parts is not None:
            request_path = parts[0]
        raw_path = request.scope.get("raw_path", b"")
        unsafe_encoding = any(
            marker in raw_path.lower() for marker in (b"%2e", b"%5c", b"%3f", b"%23")
        )
        if unsafe_encoding or not runtime_route_allowed(
            request.method, request_path, named=named is not None
        ):
            return JSONResponse({"detail": "Not found"}, status_code=404)
        headers = _forwarded_headers(
            request.headers, allowed=_FORWARDED_REQUEST_HEADERS
        )
        if "x-session-id" not in headers and (sid := _session_id(request.headers)):
            headers["x-session-id"] = sid
        if named and parts is not None:
            key = _presented_key(request.headers)
            # Production keeps the default prefix (no GE_IDENTITY__API_KEY_PREFIX set,
            # review 2026-11-10); a deployment that changes it changes this one too.
            if not key or not key.startswith(_SE_KEY_PREFIX):
                return JSONResponse(
                    {"detail": "An SE key is required"}, status_code=401
                )
            _as_litellm_key(headers, key)
            # LiteLLM's hook reads these; a caller's own x-ge-* never got this far.
            headers["x-ge-saved-key"] = named[1]
            if parts[1]:
                headers["x-ge-model"] = parts[1]
            if parts[2]:
                headers["x-ge-reasoning"] = parts[2]
        try:
            headers["x-serverless-authorization"] = f"Bearer {await identity()}"
            upstream_request = client.build_request(
                request.method,
                f"{upstream}{request_path}",
                params=request.query_params,
                headers=headers,
                content=request.stream(),
            )
            upstream_response = await client.send(upstream_request, stream=True)
        except Exception:
            return JSONResponse({"detail": "Gateway unavailable"}, status_code=502)
        response_headers = _forwarded_headers(
            upstream_response.headers, allowed=_FORWARDED_RESPONSE_HEADERS
        )
        return StreamingResponse(
            _stream_and_close(upstream_response),
            status_code=upstream_response.status_code,
            headers=response_headers,
        )

    return app


def run() -> None:
    uvicorn.run(
        create_app(),
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8080")),
        access_log=False,
    )
