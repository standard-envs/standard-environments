from __future__ import annotations

import gzip
import hashlib
import json
import logging
from collections.abc import AsyncIterator

import httpx
import pytest
from ge_gateway_runtime.main import (
    _stream_and_close,
    create_app,
    runtime_route_allowed,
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
