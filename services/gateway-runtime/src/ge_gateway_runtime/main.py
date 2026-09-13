from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from typing import Protocol

import google.auth.jwt
import httpx
import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import id_token
from starlette.background import BackgroundTask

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
        "content-type",
        "openai-beta",
        "openai-organization",
        "openai-project",
        "user-agent",
        "x-api-key",
        "x-request-id",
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


class GoogleIdTokenProvider:
    """Short-lived Cloud Run identity tokens, cached without exposing the token."""

    def __init__(self, audience: str) -> None:
        self._audience = audience
        self._token: str | None = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    async def __call__(self) -> str:
        if self._token is not None and time.time() < self._expires_at - 60:
            return self._token
        async with self._lock:
            if self._token is not None and time.time() < self._expires_at - 60:
                return self._token
            token = await asyncio.to_thread(
                id_token.fetch_id_token, GoogleAuthRequest(), self._audience
            )
            claims = google.auth.jwt.decode(token, verify=False)
            expires_at = claims.get("exp")
            if not isinstance(expires_at, (int, float)):
                raise RuntimeError("Cloud Run identity token has no expiry")
            self._token = token
            self._expires_at = float(expires_at)
            return token


def create_app(
    *,
    upstream_base_url: str | None = None,
    upstream_audience: str | None = None,
    token_provider: TokenProvider | None = None,
    http: _AsyncHttpClient | None = None,
) -> FastAPI:
    upstream = (
        upstream_base_url or os.environ.get("GE_GATEWAY_UPSTREAM_URL", "")
    ).rstrip("/")
    audience = upstream_audience or os.environ.get("GE_GATEWAY_UPSTREAM_AUDIENCE")
    if not upstream:
        raise RuntimeError("GE_GATEWAY_UPSTREAM_URL is required")
    parsed = httpx.URL(upstream)
    if parsed.scheme != "https" or not parsed.host or parsed.query or parsed.fragment:
        raise RuntimeError("gateway upstream must be a bare HTTPS origin")
    identity = token_provider or (GoogleIdTokenProvider(audience) if audience else None)
    if identity is None:
        raise RuntimeError("GE_GATEWAY_UPSTREAM_AUDIENCE is required")
    owned_client = http is None
    client = http or httpx.AsyncClient(timeout=_UPSTREAM_TIMEOUT)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        if owned_client:
            await client.aclose()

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
        request_path = f"/{runtime_path}"
        raw_path = request.scope.get("raw_path", b"")
        unsafe_encoding = any(marker in raw_path.lower() for marker in (b"%2e", b"%5c"))
        if unsafe_encoding or not runtime_route_allowed(request.method, request_path):
            return JSONResponse({"detail": "Not found"}, status_code=404)
        headers = _forwarded_headers(
            request.headers, allowed=_FORWARDED_REQUEST_HEADERS
        )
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
            upstream_response.aiter_bytes(),
            status_code=upstream_response.status_code,
            headers=response_headers,
            background=BackgroundTask(upstream_response.aclose),
        )

    return app


def run() -> None:
    uvicorn.run(
        create_app(),
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8080")),
        access_log=False,
    )
