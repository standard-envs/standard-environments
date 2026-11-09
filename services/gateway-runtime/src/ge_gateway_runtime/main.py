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
#: How an SE key starts; pinned to `ge_core.models.saved_key_routes` by a test, because
#: this service has no ge-core. A wrong match only reaches LiteLLM's allowlist.
_SE_KEY_PREFIX = "ge-sk-"
#: `/k/<saved key name>/<inference route>`: the name picks which saved key pays.
_NAMED_ROUTE = re.compile(r"/k/([a-z0-9_]+)(/.*)")
#: The bytes that can change `_EntryNamer`'s scan outside a string, and inside one.
_JSON_STRUCTURE = re.compile(rb'[{}\[\]":,]')
_JSON_STRING_STOP = re.compile(rb'["\\]')
_JSON_SPACE = b" \t\r\n"
_MODEL_KEY = b"model"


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


class _EntryNamer:
    """Writes the entry before a JSON body's top-level `model` as the body streams, so
    no body is held; anything else goes as sent, for LiteLLM's allowlist to refuse."""

    def __init__(self, entry: str) -> None:
        """Start before the body's first byte."""
        self._entry = entry.encode()
        self._finished = False
        self._depth = 0
        self._in_string = False
        self._escaped = False
        self._expecting_key = False
        self._key: bytearray | None = None
        self._value_is_model = False

    def feed(self, chunk: bytes) -> bytes:
        """The chunk as it should be sent, with the entry added once the model's opening
        quote arrives; state carries over, so a chunk may end anywhere."""
        position = self._open(chunk)
        while position < len(chunk) and not self._finished:
            if self._escaped:
                self._escaped = False
                position += 1
            elif self._in_string:
                position = self._through_string(chunk, position)
            elif not (token := _JSON_STRUCTURE.search(chunk, position)):
                break
            else:
                position = token.end()
                if self._read(token[0]):
                    return chunk[:position] + self._entry + chunk[position:]
        return chunk

    def _open(self, chunk: bytes) -> int:
        """Where the scan starts in this chunk; a body not opening an object is left."""
        if self._finished or self._depth:
            return 0
        body = chunk.lstrip(_JSON_SPACE)
        if not body:
            return len(chunk)
        if body[:1] != b"{":
            self._finished = True
            return len(chunk)
        self._depth = 1
        self._expecting_key = True
        return len(chunk) - len(body) + 1

    def _through_string(self, chunk: bytes, position: int) -> int:
        """Step over string text, keeping a key only while it could be `model`."""
        stop = _JSON_STRING_STOP.search(chunk, position)
        end = stop.start() if stop else len(chunk)
        if self._key is not None:
            if len(self._key) + end - position > len(_MODEL_KEY):
                self._key = None
            else:
                self._key += chunk[position:end]
        if stop is None:
            return end
        if stop[0] == b"\\":
            self._escaped = True
            self._key = None
        else:
            self._in_string = False
        return stop.end()

    def _read(self, token: bytes) -> bool:
        """Apply one structural byte; True when it opens the model's value."""
        if token in (b"{", b"["):
            self._depth += 1
            self._value_is_model = False
        elif token in (b"}", b"]"):
            self._depth -= 1
            self._finished = self._depth == 0
        elif self._depth > 1:
            self._in_string = token == b'"'
        elif token == b'"':
            self._in_string = True
            self._finished = self._value_is_model
            self._key = bytearray() if self._expecting_key else None
            return self._value_is_model
        elif token == b":":
            self._expecting_key = False
            self._value_is_model = self._key == _MODEL_KEY
            self._key = None
        else:
            self._expecting_key = True
            self._value_is_model = False
        return False


async def _body_on_entry(
    body: AsyncIterator[bytes], entry: str
) -> AsyncIterator[bytes]:
    """A gateway key's request body, passed on chunk by chunk with its model named."""
    namer = _EntryNamer(entry)
    async for chunk in body:
        yield namer.feed(chunk)


class _EntryRemover:
    """Takes the entry prefix out of a response, even split across stream chunks."""

    # Review (PR 1650): generated text is covered too, on purpose. LiteLLM writes the
    # prefix into error text as well as model fields, and it holds a credential id
    # callers never see in that form, so an answer matches only if someone typed it.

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
        named = _NAMED_ROUTE.fullmatch(request_path)
        if named:
            request_path = named[2]
        raw_path = request.scope.get("raw_path", b"")
        unsafe_encoding = any(marker in raw_path.lower() for marker in (b"%2e", b"%5c"))
        if unsafe_encoding or not runtime_route_allowed(request.method, request_path):
            return JSONResponse({"detail": "Not found"}, status_code=404)
        headers = _forwarded_headers(
            request.headers, allowed=_FORWARDED_REQUEST_HEADERS
        )
        if "x-session-id" not in headers and (sid := _session_id(request.headers)):
            headers["x-session-id"] = sid
        entry = None
        if named:
            key = _presented_key(request.headers)
            if not key or not key.startswith(_SE_KEY_PREFIX):
                return JSONResponse(
                    {"detail": "An SE key is required"}, status_code=401
                )
            entry = f"ge-se-{_se_key_digest('scope', key)[:32]}/{named[1]}/"
            _as_litellm_key(headers, key)
        try:
            headers["x-serverless-authorization"] = f"Bearer {await identity()}"
            content = (
                _body_on_entry(request.stream(), entry)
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
