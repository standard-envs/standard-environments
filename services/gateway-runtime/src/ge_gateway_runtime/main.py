from __future__ import annotations

import hashlib
import json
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
        "content-encoding",
        "content-type",
        "openai-beta",
        "openai-organization",
        "openai-project",
        "user-agent",
        "x-api-key",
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
#: A key made in Settings; pinned to `ge_core.models.gateway_keys` by a test, because
#: this service has no ge-core. A wrong match only reaches LiteLLM's allowlist.
_GATEWAY_KEY = re.compile(r"sk-ge-gw-([0-9a-f]{32})-[0-9a-f]{64}")


class _AsyncHttpClient(Protocol):
    def build_request(self, *args: object, **kwargs: object) -> httpx.Request: ...

    async def send(
        self, request: httpx.Request, *, stream: bool = False
    ) -> httpx.Response: ...


def runtime_route_allowed(method: str, path: str) -> bool:
    """Return whether one normalized request is part of the runtime contract."""
    if (
        "\\" in path
        or "//" in path
        or any(segment in {".", ".."} for segment in path.split("/"))
    ):
        return False
    normalized_method = method.upper()
    exact_methods = _ALLOWED_EXACT.get(path)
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


def _gateway_entry(key: str | None) -> str | None:
    """The model prefix a gateway key's calls sit under, or None for any other key."""
    matched = _GATEWAY_KEY.fullmatch(key) if key else None
    return f"ge-gw-{matched[1]}/" if matched else None


def _named_on_entry(body: bytes, entry: str) -> bytes:
    """A JSON body's model under the entry; anything else goes as sent, for LiteLLM
    to refuse under the key's allowlist."""
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return body
    if not isinstance(payload, dict) or not isinstance(payload.get("model"), str):
        return body
    payload["model"] = f"{entry}{payload['model']}"
    return json.dumps(payload, ensure_ascii=False).encode()


class _EntryRemover:
    """Takes the entry prefix out of a response, even split across stream chunks."""

    def __init__(self, entry: str) -> None:
        """Start with nothing held back."""
        self._entry = entry.encode()
        self._held = b""

    def feed(self, chunk: bytes) -> bytes:
        """The chunk without the prefix, keeping back only a tail that may begin one."""
        text = (self._held + chunk).replace(self._entry, b"")
        for size in range(min(len(self._entry) - 1, len(text)), 0, -1):
            if text.endswith(self._entry[:size]):
                self._held = text[-size:]
                return text[:-size]
        self._held = b""
        return text

    def flush(self) -> bytes:
        """Whatever was held back when the stream ended."""
        held, self._held = self._held, b""
        return held


async def _stream_and_close(response: httpx.Response) -> AsyncIterator[bytes]:
    try:
        async for chunk in response.aiter_bytes():
            yield chunk
    finally:
        await response.aclose()


async def _stream_without_entry(
    response: httpx.Response, entry: str
) -> AsyncIterator[bytes]:
    """The response as `_stream_and_close` sends it, showing only real model names."""
    remover = _EntryRemover(entry)
    try:
        async for chunk in response.aiter_bytes():
            if cleaned := remover.feed(chunk):
                yield cleaned
        if tail := remover.flush():
            yield tail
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
        raw_path = request.scope.get("raw_path", b"")
        unsafe_encoding = any(marker in raw_path.lower() for marker in (b"%2e", b"%5c"))
        if unsafe_encoding or not runtime_route_allowed(request.method, request_path):
            return JSONResponse({"detail": "Not found"}, status_code=404)
        headers = _forwarded_headers(
            request.headers, allowed=_FORWARDED_REQUEST_HEADERS
        )
        if "x-session-id" not in headers and (sid := _session_id(request.headers)):
            headers["x-session-id"] = sid
        entry = _gateway_entry(_presented_key(request.headers))
        try:
            headers["x-serverless-authorization"] = f"Bearer {await identity()}"
            # Only a gateway key's body is read; every other key still streams.
            content: AsyncIterator[bytes] | bytes = (
                _named_on_entry(await request.body(), entry)
                if entry is not None and request.method == "POST"
                else request.stream()
            )
            upstream_request = client.build_request(
                request.method,
                f"{upstream}{request_path}",
                params=request.query_params,
                headers=headers,
                content=content,
            )
            upstream_response = await client.send(upstream_request, stream=True)
        except Exception:
            return JSONResponse({"detail": "Gateway unavailable"}, status_code=502)
        response_headers = _forwarded_headers(
            upstream_response.headers, allowed=_FORWARDED_RESPONSE_HEADERS
        )
        return StreamingResponse(
            _stream_without_entry(upstream_response, entry)
            if entry is not None
            else _stream_and_close(upstream_response),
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
