from __future__ import annotations

import gzip
import hashlib
import json
import logging
from collections.abc import AsyncIterator

import httpx
import pytest
from ge_gateway_runtime.main import (
    _ALLOWED_EXACT,
    _NAMED_ROUTE,
    _SE_KEY_PREFIX,
    _EntryNamer,
    _se_key_digest,
    _stream_and_close,
    create_app,
    runtime_route_allowed,
)

from ge_core.models.saved_key_routes import (
    SAVED_KEY_NAME_PATTERN,
    SE_KEY_PREFIX,
    se_key_bearer,
    se_key_scope,
)


class ByteStream(httpx.AsyncByteStream):
    def __init__(self, *chunks: bytes) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


class FailingByteStream(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"first"
        raise RuntimeError("upstream stream failed")

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_stream_failure_closes_upstream_response() -> None:
    stream = FailingByteStream()
    response = httpx.Response(200, stream=stream)
    chunks = _stream_and_close(response)

    assert await anext(chunks) == b"first"
    with pytest.raises(RuntimeError, match="upstream stream failed"):
        await anext(chunks)

    assert stream.closed


def test_owned_upstream_client_bounds_transport_without_limiting_stream_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_timeout: httpx.Timeout | None = None

    def async_client(*, timeout: httpx.Timeout) -> object:
        nonlocal observed_timeout
        observed_timeout = timeout
        return object()

    monkeypatch.setattr(httpx, "AsyncClient", async_client)
    create_app(
        upstream_base_url="https://litellm-admin.example",
        upstream_audience="https://litellm-admin.example",
        token_provider=_unused_identity,
    )

    assert observed_timeout is not None
    assert observed_timeout.connect == 10.0
    assert observed_timeout.write == 30.0
    assert observed_timeout.pool == 10.0
    assert observed_timeout.read is None


async def _unused_identity() -> str:
    return "unused"


@pytest.mark.parametrize(
    "upstream",
    (
        "https://litellm-admin.example/management",
        "https://litellm-admin.example?tenant=secret",
        "https://litellm-admin.example#fragment",
    ),
)
def test_upstream_must_be_a_bare_https_origin(upstream: str) -> None:
    with pytest.raises(RuntimeError, match="bare HTTPS origin"):
        create_app(
            upstream_base_url=upstream,
            upstream_audience="https://litellm-admin.example",
            token_provider=_unused_identity,
        )


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/v1/chat/completions"),
        ("POST", "/v1/messages"),
        ("POST", "/v1/messages/count_tokens"),
        ("POST", "/v1/responses"),
        ("POST", "/v1/responses/compact"),
        ("GET", "/v1/models"),
        ("GET", "/v1/models/served-model"),
    ],
)
def test_runtime_route_allowlist_accepts_only_inference_contract(
    method: str, path: str
) -> None:
    assert runtime_route_allowed(method, path)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/key/generate"),
        ("POST", "/model/new"),
        ("GET", "/model/info"),
        ("GET", "/v1/model/info"),
        ("GET", "/user/list"),
        ("GET", "/team/list"),
        ("GET", "/spend/logs"),
        ("GET", "/config"),
        ("GET", "/openapi.json"),
        ("GET", "/docs"),
        ("POST", "/v1/chat/completions/../key/generate"),
        ("POST", "/v1/chat/completions\\..\\key\\generate"),
        ("POST", "/v1//chat/completions"),
        ("GET", "/v1/models/"),
        ("DELETE", "/v1/models/served-model"),
        ("GET", "/v1/responses"),
        ("GET", "/v1/responses/response-1"),
        ("POST", "/v1/responses/response-1/cancel"),
    ],
)
def test_runtime_route_allowlist_rejects_management_and_near_misses(
    method: str, path: str
) -> None:
    assert not runtime_route_allowed(method, path)


@pytest.mark.asyncio
async def test_proxy_preserves_virtual_key_and_replaces_forged_cloud_run_identity() -> (
    None
):
    seen: httpx.Request | None = None

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal seen
        seen = request
        return httpx.Response(
            200,
            headers={"content-type": "application/json", "set-cookie": "admin=1"},
            stream=ByteStream(b'{"ok":true}'),
        )

    async def identity() -> str:
        return "trusted-id-token"

    upstream = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    app = create_app(
        upstream_base_url="https://litellm-admin.example",
        upstream_audience="https://litellm-admin.example",
        token_provider=identity,
        http=upstream,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        response = await client.post(
            "/v1/chat/completions?trace=yes",
            headers={
                "Authorization": "Bearer job-virtual-key",
                "X-Serverless-Authorization": "Bearer forged-token",
                "Cookie": "gateway-admin=session",
            },
            json={"model": "job-model", "messages": []},
        )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert "set-cookie" not in response.headers
    assert seen is not None
    assert seen.url == "https://litellm-admin.example/v1/chat/completions?trace=yes"
    assert seen.headers["authorization"] == "Bearer job-virtual-key"
    assert seen.headers["x-serverless-authorization"] == "Bearer trusted-id-token"
    assert "cookie" not in seen.headers
    assert json.loads(seen.content) == {"model": "job-model", "messages": []}


@pytest.mark.asyncio
async def test_proxy_passes_a_trials_session_id_and_cache_key_through_unchanged() -> (
    None
):
    """Probe 2026-10-18: OpenRouter keeps a session on the provider holding its
    cache from the body's `session_id` or `prompt_cache_key`, which Harbor sends."""
    seen: httpx.Request | None = None

    async def handler(request: httpx.Request) -> httpx.Response:
        """Keep the forwarded request and answer as the gateway would."""
        nonlocal seen
        seen = request
        return httpx.Response(200, stream=ByteStream(b"{}"))

    async def identity() -> str:
        """The Cloud Run identity token the facade attaches."""
        return "trusted-id-token"

    app = create_app(
        upstream_base_url="https://litellm-admin.example",
        upstream_audience="https://litellm-admin.example",
        token_provider=identity,
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    body = {
        "model": "job-model",
        "messages": [],
        "session_id": "trial-a__agent",
        "prompt_cache_key": "trial-a__agent",
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer job-virtual-key"},
            json=body,
        )

    assert response.status_code == 200
    assert seen is not None
    assert json.loads(seen.content) == body


def _job_session(key: str) -> str:
    """The per-job header the facade derives, never the virtual key."""
    return "ge-" + hashlib.sha256(key.encode()).hexdigest()[:40]


@pytest.mark.asyncio
async def test_proxy_adds_a_stable_per_job_session_header_when_the_client_sent_none():
    """One job key stays on one session id; a different key gets a different one."""
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        """Keep each forwarded request and answer as the gateway would."""
        seen.append(request)
        return httpx.Response(200, stream=ByteStream(b"{}"))

    async def identity() -> str:
        """The Cloud Run identity token the facade attaches."""
        return "trusted-id-token"

    app = create_app(
        upstream_base_url="https://litellm-admin.example",
        upstream_audience="https://litellm-admin.example",
        token_provider=identity,
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        for token in ("job-virtual-key", "job-virtual-key", "other-virtual-key"):
            response = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {token}"},
                json={"model": "job-model", "messages": []},
            )
            assert response.status_code == 200

    assert len(seen) == 3
    first, second, other = (request.headers["x-session-id"] for request in seen)
    assert first == second == _job_session("job-virtual-key")
    assert other == _job_session("other-virtual-key")
    assert first != other
    assert len(first) == 43 and all(char in "0123456789abcdef" for char in first[3:])
    assert "job-virtual-key" not in first
    assert "other-virtual-key" not in other


@pytest.mark.asyncio
async def test_proxy_derives_the_same_session_when_the_bearer_scheme_case_changes() -> (
    None
):
    """A case-insensitive Bearer scheme still hashes only the virtual key."""
    seen: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        """Keep each forwarded session id and answer as the gateway would."""
        seen.append(request.headers["x-session-id"])
        return httpx.Response(200, stream=ByteStream(b"{}"))

    async def identity() -> str:
        """The Cloud Run identity token the facade attaches."""
        return "trusted-id-token"

    app = create_app(
        upstream_base_url="https://litellm-admin.example",
        upstream_audience="https://litellm-admin.example",
        token_provider=identity,
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        for scheme in ("Bearer", "bearer", "BEARER"):
            response = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"{scheme} job-virtual-key"},
                json={"model": "job-model", "messages": []},
            )
            assert response.status_code == 200

    assert seen == [_job_session("job-virtual-key")] * 3


@pytest.mark.asyncio
async def test_proxy_keeps_a_client_supplied_session_header() -> None:
    """A client x-session-id is forwarded as sent and not replaced."""
    seen: httpx.Request | None = None

    async def handler(request: httpx.Request) -> httpx.Response:
        """Keep the forwarded request and answer as the gateway would."""
        nonlocal seen
        seen = request
        return httpx.Response(200, stream=ByteStream(b"{}"))

    async def identity() -> str:
        """The Cloud Run identity token the facade attaches."""
        return "trusted-id-token"

    app = create_app(
        upstream_base_url="https://litellm-admin.example",
        upstream_audience="https://litellm-admin.example",
        token_provider=identity,
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            headers={
                "Authorization": "Bearer job-virtual-key",
                "x-session-id": "client-session",
            },
            json={"model": "job-model", "messages": []},
        )

    assert response.status_code == 200
    assert seen is not None
    assert seen.headers["x-session-id"] == "client-session"
    assert seen.headers["x-session-id"] != _job_session("job-virtual-key")


@pytest.mark.asyncio
async def test_proxy_derives_the_session_from_x_api_key_on_the_anthropic_route() -> (
    None
):
    """The Anthropic route's x-api-key is the credential the session id hashes."""
    seen: httpx.Request | None = None

    async def handler(request: httpx.Request) -> httpx.Response:
        """Keep the forwarded request and answer as the gateway would."""
        nonlocal seen
        seen = request
        return httpx.Response(200, stream=ByteStream(b"{}"))

    async def identity() -> str:
        """The Cloud Run identity token the facade attaches."""
        return "trusted-id-token"

    app = create_app(
        upstream_base_url="https://litellm-admin.example",
        upstream_audience="https://litellm-admin.example",
        token_provider=identity,
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        response = await client.post(
            "/v1/messages",
            headers={"x-api-key": "anthropic-virtual-key"},
            json={"model": "job-model", "messages": []},
        )

    assert response.status_code == 200
    assert seen is not None
    assert seen.headers["x-session-id"] == _job_session("anthropic-virtual-key")
    assert "anthropic-virtual-key" not in seen.headers["x-session-id"]


@pytest.mark.asyncio
async def test_proxy_leaves_the_body_untouched_when_it_adds_the_session_header() -> (
    None
):
    """Adding the session header does not read or rewrite the streamed body."""
    seen: httpx.Request | None = None

    async def handler(request: httpx.Request) -> httpx.Response:
        """Keep the forwarded request and answer as the gateway would."""
        nonlocal seen
        seen = request
        return httpx.Response(200, stream=ByteStream(b"{}"))

    async def identity() -> str:
        """The Cloud Run identity token the facade attaches."""
        return "trusted-id-token"

    body = (
        b'{"model":"job-model","messages":[],"session_id":"trial-a__agent",'
        b'"prompt_cache_key":"trial-a__agent"}'
    )
    app = create_app(
        upstream_base_url="https://litellm-admin.example",
        upstream_audience="https://litellm-admin.example",
        token_provider=identity,
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            headers={
                "Authorization": "Bearer job-virtual-key",
                "content-type": "application/json",
            },
            content=body,
        )

    assert response.status_code == 200
    assert seen is not None
    assert seen.content == body
    assert seen.headers["x-session-id"] == _job_session("job-virtual-key")


@pytest.mark.asyncio
async def test_proxy_forwards_anthropic_api_key_without_other_secrets() -> None:
    seen: httpx.Request | None = None

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal seen
        seen = request
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            stream=ByteStream(b'{"content":[]}'),
        )

    async def identity() -> str:
        return "trusted-id-token"

    app = create_app(
        upstream_base_url="https://litellm-admin.example",
        upstream_audience="https://litellm-admin.example",
        token_provider=identity,
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        response = await client.post(
            "/v1/messages",
            headers={
                "x-api-key": "anthropic-virtual-key",
                "x-internal-secret": "must-not-forward",
                "x-serverless-authorization": "Bearer forged-token",
            },
            json={"model": "job-model", "messages": []},
        )

    assert response.status_code == 200
    assert seen is not None
    assert seen.headers["x-api-key"] == "anthropic-virtual-key"
    assert seen.headers["x-serverless-authorization"] == "Bearer trusted-id-token"
    assert "x-internal-secret" not in seen.headers


@pytest.mark.asyncio
async def test_proxy_preserves_compressed_request_content_encoding() -> None:
    seen: httpx.Request | None = None

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal seen
        seen = request
        return httpx.Response(200, stream=ByteStream(b"{}"))

    async def identity() -> str:
        return "trusted-id-token"

    content = gzip.compress(b'{"model":"job-model","messages":[]}')
    app = create_app(
        upstream_base_url="https://litellm-admin.example",
        upstream_audience="https://litellm-admin.example",
        token_provider=identity,
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            headers={
                "content-encoding": "gzip",
                "content-type": "application/json",
            },
            content=content,
        )

    assert response.status_code == 200
    assert seen is not None
    assert seen.headers["content-encoding"] == "gzip"
    assert seen.headers["content-type"] == "application/json"
    assert seen.content == content


@pytest.mark.asyncio
async def test_management_route_is_rejected_without_contacting_upstream() -> None:
    contacted = False

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal contacted
        contacted = True
        return httpx.Response(200)

    async def identity() -> str:
        raise AssertionError("management rejection must not mint an identity token")

    app = create_app(
        upstream_base_url="https://litellm-admin.example",
        upstream_audience="https://litellm-admin.example",
        token_provider=identity,
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        response = await client.post(
            "/key/generate",
            headers={"Authorization": "Bearer job-virtual-key"},
            json={"max_budget": 1000000},
        )

    assert response.status_code == 404
    assert not contacted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    (
        "/v1/chat/completions/%2e%2e/%2e%2e/key/generate",
        "/v1/models/%5c..%5ckey%5cgenerate",
    ),
)
async def test_encoded_path_confusion_is_rejected(path: str) -> None:
    contacted = False

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal contacted
        contacted = True
        return httpx.Response(200)

    async def identity() -> str:
        raise AssertionError("rejection must not mint an identity token")

    app = create_app(
        upstream_base_url="https://litellm-admin.example",
        upstream_audience="https://litellm-admin.example",
        token_provider=identity,
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        response = await client.post(path)

    assert response.status_code == 404
    assert not contacted


@pytest.mark.asyncio
async def test_rejected_management_request_does_not_log_secret(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "sk-management-secret-in-query"

    async def identity() -> str:
        raise AssertionError("rejection must not mint an identity token")

    app = create_app(
        upstream_base_url="https://litellm-admin.example",
        upstream_audience="https://litellm-admin.example",
        token_provider=identity,
        http=httpx.AsyncClient(transport=httpx.MockTransport(lambda _: None)),
    )
    caplog.set_level(logging.DEBUG, logger="ge_gateway_runtime")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        response = await client.get(f"/spend/logs?api_key={secret}")

    assert response.status_code == 404
    application_logs = "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("ge_gateway_runtime")
    )
    assert secret not in application_logs


@pytest.mark.asyncio
async def test_upstream_failure_is_sanitized() -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("secret internal host details")

    async def identity() -> str:
        return "trusted-id-token"

    app = create_app(
        upstream_base_url="https://litellm-admin.example",
        upstream_audience="https://litellm-admin.example",
        token_provider=identity,
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        response = await client.post("/v1/responses", json={})

    assert response.status_code == 502
    assert response.json() == {"detail": "Gateway unavailable"}
    assert "secret internal" not in response.text


@pytest.mark.asyncio
async def test_streaming_response_is_forwarded_incrementally() -> None:
    async def chunks() -> AsyncIterator[bytes]:
        yield b"data: one\n\n"
        yield b"data: two\n\n"

    async def streaming_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream", "x-secret": "no"},
            stream=ByteStream(*[chunk async for chunk in chunks()]),
        )

    async def identity() -> str:
        return "trusted-id-token"

    app = create_app(
        upstream_base_url="https://litellm-admin.example",
        upstream_audience="https://litellm-admin.example",
        token_provider=identity,
        http=httpx.AsyncClient(transport=httpx.MockTransport(streaming_handler)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        response = await client.post(
            "/v1/responses",
            headers={"Authorization": "Bearer job-virtual-key"},
            json={"model": "job-model", "stream": True},
        )

    assert response.content == b"data: one\n\ndata: two\n\n"
    assert response.headers["content-type"].startswith("text/event-stream")
    assert "x-secret" not in response.headers


@pytest.mark.asyncio
async def test_compressed_upstream_response_is_decoded_when_encoding_is_filtered() -> (
    None
):
    content = b'{"choices":[{"message":{"content":"decoded"}}]}'
    compressed = gzip.compress(content)

    async def handler(_request: httpx.Request) -> httpx.Response:
        midpoint = len(compressed) // 2
        return httpx.Response(
            200,
            headers={
                "content-encoding": "gzip",
                "content-type": "application/json",
            },
            stream=ByteStream(compressed[:midpoint], compressed[midpoint:]),
        )

    async def identity() -> str:
        return "trusted-id-token"

    app = create_app(
        upstream_base_url="https://litellm-admin.example",
        upstream_audience="https://litellm-admin.example",
        token_provider=identity,
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        response = await client.post("/v1/chat/completions", json={})

    assert response.content == content
    assert "content-encoding" not in response.headers


SE_KEY = "ge-sk-0123456789ab.secret-part-of-the-key"
NAME = "anthro_4"
ENTRY = f"ge-se-{se_key_scope(SE_KEY)}/{NAME}/"


class _RecordingClient:
    """An upstream client that keeps what the facade handed `build_request`."""

    def __init__(self, handler) -> None:
        """Serve every call from *handler*."""
        self._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.content: object = None

    def build_request(self, *args: object, **kwargs: object) -> httpx.Request:
        """Keep the body as handed over, before httpx reads it."""
        self.content = kwargs.get("content")
        return self._http.build_request(*args, **kwargs)

    async def send(
        self, request: httpx.Request, *, stream: bool = False
    ) -> httpx.Response:
        """Send through the mock transport."""
        return await self._http.send(request, stream=stream)


async def _facade(handler, **call):
    """One call through the facade to *handler*; returns the response."""

    async def identity() -> str:
        """The Cloud Run identity token the facade attaches."""
        return "trusted-id-token"

    app = create_app(
        upstream_base_url="https://litellm-admin.example",
        upstream_audience="https://litellm-admin.example",
        token_provider=identity,
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        return await client.request(**call)


def _bearer(key: str = SE_KEY) -> dict[str, str]:
    """The header an OpenAI-style tool sends."""
    return {"Authorization": f"Bearer {key}"}


def test_facade_and_core_derive_the_same_values() -> None:
    """The facade has its own copies so it needs no ge-core; this pins them together."""
    assert _SE_KEY_PREFIX == SE_KEY_PREFIX
    assert _se_key_digest("scope", SE_KEY)[:32] == se_key_scope(SE_KEY)
    assert f"sk-ge-se-{_se_key_digest('bearer', SE_KEY)}" == se_key_bearer(SE_KEY)
    assert _NAMED_ROUTE.pattern == f"/k/({SAVED_KEY_NAME_PATTERN[1:-1]})(/.*)"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    sorted(path for path, methods in _ALLOWED_EXACT.items() if "POST" in methods),
)
async def test_an_se_key_names_its_entry_on_every_model_carrying_route(
    path: str,
) -> None:
    """The caller writes a real model name; the gateway sees the entry-qualified one."""
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        """Keep the forwarded request."""
        seen.append(request)
        return httpx.Response(200, stream=ByteStream(b"{}"))

    response = await _facade(
        handler,
        method="POST",
        url=f"/k/{NAME}{path}",
        headers=_bearer(),
        json={"model": "claude-opus-5-5", "messages": [], "stream": True},
    )

    assert response.status_code == 200
    assert json.loads(seen[0].content) == {
        "model": f"{ENTRY}claude-opus-5-5",
        "messages": [],
        "stream": True,
    }
    assert seen[0].url.path == path
    assert seen[0].headers["authorization"] == f"Bearer {se_key_bearer(SE_KEY)}"


@pytest.mark.asyncio
async def test_an_se_key_in_x_api_key_is_read_too() -> None:
    """Anthropic-style tools send the key in x-api-key."""
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        """Keep the forwarded request."""
        seen.append(request)
        return httpx.Response(200, stream=ByteStream(b"{}"))

    await _facade(
        handler,
        method="POST",
        url=f"/k/{NAME}/v1/messages",
        headers={"x-api-key": SE_KEY},
        json={"model": "anthropic/claude-opus-5-5", "messages": []},
    )

    assert json.loads(seen[0].content)["model"] == f"{ENTRY}anthropic/claude-opus-5-5"
    assert seen[0].headers["x-api-key"] == se_key_bearer(SE_KEY)
    assert SE_KEY not in str(seen[0].headers)


@pytest.mark.asyncio
async def test_other_keys_are_untouched_and_their_bodies_still_stream() -> None:
    """Job and platform keys keep the streamed, unread request body."""
    calls: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        """Keep the forwarded request."""
        calls.append(request)
        return httpx.Response(200, stream=ByteStream(f"{ENTRY}x".encode()))

    async def identity() -> str:
        """The Cloud Run identity token the facade attaches."""
        return "trusted-id-token"

    upstream = _RecordingClient(handler)
    app = create_app(
        upstream_base_url="https://litellm-admin.example",
        upstream_audience="https://litellm-admin.example",
        token_provider=identity,
        http=upstream,
    )
    body = b'{"model": "job-model"}'
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        response = await client.post(
            "/v1/chat/completions", headers=_bearer("job-virtual-key"), content=body
        )

    assert not isinstance(upstream.content, bytes)
    assert calls[0].content == body
    assert response.content == f"{ENTRY}x".encode()


@pytest.mark.asyncio
async def test_an_se_keys_body_goes_on_before_it_has_all_arrived() -> None:
    """PR 1650 review: a made-up key must not make the facade hold a whole body."""
    pieces = (b'{"model":"m","messages":[', b'"' + b"x" * 1024 + b'"', b"]}")
    pulled = 0
    pulled_at_send: int | None = None
    forwarded = b""

    async def body() -> AsyncIterator[bytes]:
        """The caller's body, counted as the facade takes it."""
        nonlocal pulled
        for piece in pieces:
            pulled += 1
            yield piece

    class Upstream(httpx.AsyncBaseTransport):
        """Sees the request before reading it, as a real connection does."""

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            """Note how much of the body the facade had taken when the call went out."""
            nonlocal pulled_at_send, forwarded
            pulled_at_send = pulled
            forwarded = await request.aread()
            return httpx.Response(200, stream=ByteStream(b"{}"))

    async def identity() -> str:
        """The Cloud Run identity token the facade attaches."""
        return "trusted-id-token"

    app = create_app(
        upstream_base_url="https://litellm-admin.example",
        upstream_audience="https://litellm-admin.example",
        token_provider=identity,
        http=httpx.AsyncClient(transport=Upstream()),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        response = await client.post(
            f"/k/{NAME}/v1/chat/completions", headers=_bearer(), content=body()
        )

    assert response.status_code == 200
    assert pulled_at_send is not None and pulled_at_send < len(pieces)
    assert forwarded == b"".join(pieces).replace(b'"m"', f'"{ENTRY}m"'.encode())


@pytest.mark.parametrize(
    ("body", "named"),
    [
        (b'{"model":"m"}', b'{"model":"ENTRYm"}'),
        (
            b' \n{ "stream" : true ,\t"model" : "m" }',
            b' \n{ "stream" : true ,\t"model" : "ENTRYm" }',
        ),
        (
            b'{"a":{"model":"no"},"b":["model",":"],"model":"m"}',
            b'{"a":{"model":"no"},"b":["model",":"],"model":"ENTRYm"}',
        ),
        (
            b'{"a":"\\"model\\":\\"no\\"","model":"m"}',
            b'{"a":"\\"model\\":\\"no\\"","model":"ENTRYm"}',
        ),
        (
            b'{"modelx":"no","mod":"no","model":"m"}',
            b'{"modelx":"no","mod":"no","model":"ENTRYm"}',
        ),
        (b'{"model":"m","model":"second"}', b'{"model":"ENTRYm","model":"second"}'),
        (b'{"a":"model","b":"m"}', b'{"a":"model","b":"m"}'),
        (b'{"mod\\u0065l":"no"}', b'{"mod\\u0065l":"no"}'),
        (b'{"model":null,"b":"m"}', b'{"model":null,"b":"m"}'),
        (b'{"a":{}}  {"model":"no"}', b'{"a":{}}  {"model":"no"}'),
    ],
)
def test_the_top_level_model_is_named_wherever_the_body_is_cut(
    body: bytes, named: bytes
) -> None:
    """Chunks end anywhere on the wire, so every cut must give the same bytes."""
    expected = named.replace(b"ENTRY", ENTRY.encode())
    for cut in range(len(body) + 1):
        namer = _EntryNamer(ENTRY)
        assert namer.feed(body[:cut]) + namer.feed(body[cut:]) == expected, cut
    namer = _EntryNamer(ENTRY)
    assert b"".join(namer.feed(body[i : i + 1]) for i in range(len(body))) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        b"not json at all",
        b"\xff\xfe binary",
        b'["model", "x"]',
        b'{"messages": []}',
        b'{"model": 7}',
        gzip.compress(b'{"model": "x"}'),
    ],
)
async def test_a_body_with_no_model_to_name_goes_as_sent(body: bytes) -> None:
    """LiteLLM refuses it under the key's allowlist; the facade decides nothing."""
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        """Keep the forwarded request."""
        seen.append(request)
        return httpx.Response(403, stream=ByteStream(b"{}"))

    response = await _facade(
        handler,
        method="POST",
        url=f"/k/{NAME}/v1/chat/completions",
        headers=_bearer(),
        content=body,
    )

    assert response.status_code == 403
    assert seen[0].content == body


@pytest.mark.asyncio
async def test_an_se_keys_response_shows_only_real_model_names() -> None:
    """LiteLLM echoes the entry-qualified name; the caller never sees it."""

    async def handler(_request: httpx.Request) -> httpx.Response:
        """Echo the name as LiteLLM does."""
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            stream=ByteStream(f'{{"model":"{ENTRY}claude-opus-5-5"}}'.encode()),
        )

    response = await _facade(
        handler,
        method="POST",
        url=f"/k/{NAME}/v1/chat/completions",
        headers=_bearer(),
        json={"model": "claude-opus-5-5"},
    )

    assert response.json() == {"model": "claude-opus-5-5"}


@pytest.mark.asyncio
async def test_a_refusal_shows_only_real_model_names_too() -> None:
    """An allowlist refusal quotes the entry name, which means nothing to the caller."""

    async def handler(_request: httpx.Request) -> httpx.Response:
        """Refuse as LiteLLM does, quoting the key's allowed models."""
        return httpx.Response(
            403, stream=ByteStream(f"key may only call ['{ENTRY}*']".encode())
        )

    response = await _facade(
        handler,
        method="POST",
        url=f"/k/{NAME}/v1/chat/completions",
        headers=_bearer(),
        json={"model": "x"},
    )

    assert response.status_code == 403
    assert ENTRY not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("split", range(1, len(ENTRY)))
async def test_a_name_split_across_stream_chunks_is_still_removed(split: int) -> None:
    """Chunks fall anywhere, including inside the prefix."""
    whole = f'data: {{"model":"{ENTRY}gpt-6"}}\n\n'.encode()
    start = whole.index(ENTRY.encode()) + split

    async def handler(_request: httpx.Request) -> httpx.Response:
        """Stream the event in two pieces cut inside the prefix."""
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=ByteStream(whole[:start], whole[start:]),
        )

    response = await _facade(
        handler,
        method="POST",
        url=f"/k/{NAME}/v1/responses",
        headers=_bearer(),
        json={"model": "gpt-6", "stream": True},
    )

    assert response.content == b'data: {"model":"gpt-6"}\n\n'


@pytest.mark.asyncio
async def test_a_stream_ending_on_a_partial_prefix_keeps_those_bytes() -> None:
    """Text that only looks like the start of the prefix is not lost."""
    tail = ENTRY[:5].encode()

    async def handler(_request: httpx.Request) -> httpx.Response:
        """End the stream on the first few bytes of the prefix."""
        return httpx.Response(200, stream=ByteStream(b"answer ", tail))

    response = await _facade(
        handler,
        method="POST",
        url=f"/k/{NAME}/v1/responses",
        headers=_bearer(),
        json={"model": "gpt-6"},
    )

    assert response.content == b"answer " + tail


@pytest.mark.asyncio
async def test_a_model_list_call_is_not_read_but_its_names_are_cleaned() -> None:
    """`GET /v1/models` has no body to name an entry in."""
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        """List one model under the entry, as LiteLLM does."""
        seen.append(request)
        return httpx.Response(
            200, stream=ByteStream(f'{{"data":[{{"id":"{ENTRY}gpt-6"}}]}}'.encode())
        )

    response = await _facade(
        handler, method="GET", url=f"/k/{NAME}/v1/models", headers=_bearer()
    )

    assert seen[0].content == b""
    assert response.json() == {"data": [{"id": "gpt-6"}]}


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["job-virtual-key", "sk-anything", ""])
async def test_a_named_route_needs_an_se_key(key: str) -> None:
    """A name picks one of an SE key's saved keys, so no other key may use one."""
    calls: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        """Keep any call that got through."""
        calls.append(request)
        return httpx.Response(200, stream=ByteStream(b"{}"))

    response = await _facade(
        handler,
        method="POST",
        url=f"/k/{NAME}/v1/messages",
        headers=_bearer(key) if key else {},
        json={"model": "m"},
    )

    assert response.status_code == 401
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["Anthro-4", "a b", "a.b"])
async def test_a_name_outside_the_rule_is_not_a_route(name: str) -> None:
    """Names are lowercase, digits and underscores; anything else is not found."""
    calls: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        """Keep any call that got through."""
        calls.append(request)
        return httpx.Response(200, stream=ByteStream(b"{}"))

    response = await _facade(
        handler,
        method="POST",
        url=f"/k/{name}/v1/messages",
        headers=_bearer(),
        json={"model": "m"},
    )

    assert response.status_code == 404
    assert calls == []
