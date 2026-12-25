"""Offline unit tests for hosted team CLI proxy launch scope and native operations."""

from __future__ import annotations

import asyncio
import errno
import gzip
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from starlette.requests import Request

from ge_api.db.tables import JobCredential, JobSeatCredential, JobSubmission
from ge_api.routers import cli_proxy
from ge_api.services import api_proxy, signed_tokens
from ge_api.services.run_group_lanes import EXECUTION_LANES
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
    CredentialShapeRejected,
)
from ge_core.ports.runner import RunStatus

PUBLIC_URL = "https://proxy.example.com/cli"
TAILNET_URL = "https://peer.example.ts.net"


async def _park_receive():
    """Keep ASGI disconnect listener parked until StreamingResponse cancels it."""
    await asyncio.Future()


def _credential(
    *,
    provider: CredentialProvider = CredentialProvider.OPENAI,
    tailnet_id=None,
    proxy_url: str = PUBLIC_URL,
    secret_ref: str = "vault/proxy-v1",
    proxy_models: list[str] | None = None,
    user_id: str = "owner",
):
    """Build a mocked API proxy UserCredential row."""
    return SimpleNamespace(
        credential_id=uuid4(),
        user_id=user_id,
        provider=provider,
        kind=CredentialKind.API_PROXY,
        secret_ref=secret_ref,
        proxy_url=proxy_url,
        tailnet_id=tailnet_id,
        revoked_at=None,
        expires_at=None,
        proxy_listed_at=None,
        proxy_models=list(proxy_models) if proxy_models is not None else ["gpt-6-luna"],
        proxy_capabilities=None,
    )


def _binding(
    *,
    provider: str = "openai",
    protocol: str = "responses",
    harness: str = "codex",
    model: str = "gpt-6-luna",
    version: str = "0.178.0",
    effort: str | None = "high",
    kind: str = "api_proxy",
    route: str = "proxy",
) -> dict[str, object]:
    """Build a frozen JobSeatCredential.binding mapping."""
    return {
        "provider": provider,
        "kind": kind,
        "route": route,
        "protocol": protocol,
        "harness": harness,
        "version": version,
        "model": model,
        "effort": effort,
    }


def _job(
    *,
    generation: str | None = "wf-gen-1",
    status: RunStatus = RunStatus.RUNNING,
    cancel_requested_at=None,
    submitted_by: str = "owner",
    env: list[SimpleNamespace] | None = None,
):
    """Build a mocked team JobSubmission row."""
    return SimpleNamespace(
        job_id=uuid4(),
        workflow_run_id=generation,
        status=status,
        cancel_requested_at=cancel_requested_at,
        submitted_by=submitted_by,
        harbor_job_config={"agents": [{"name": "team-harness"}]},
        env=env or [],
    )


def _session_for(
    *,
    credential,
    job,
    seat_credentials: dict[tuple[object, str], SimpleNamespace] | None = None,
    judge_credential=None,
    job_env: list[SimpleNamespace] | None = None,
    tailnet_ref: str | None = "vault/tailnet-v1",
):
    """Build an AsyncSession mock routing gets/scalars by SQLAlchemy entity."""
    session = AsyncMock()
    seat_map = seat_credentials or {}
    env_rows = job_env or []

    async def get_entity(entity, key, **kwargs):
        if entity is JobSubmission:
            return job if key == job.job_id else None
        if entity is JobSeatCredential:
            return seat_map.get(key)
        if entity is JobCredential:
            if key == (job.job_id, CredentialRole.JUDGE):
                return judge_credential
            return None
        return None

    async def scalar_query(query):
        text = str(query)
        if "user_tailnets" in text:
            return tailnet_ref
        if "user_credentials" in text:
            return credential
        return None

    async def scalars_query(query):
        text = str(query)
        if "job_env" in text:
            return list(env_rows)
        return []

    session.get.side_effect = get_entity
    session.scalar.side_effect = scalar_query
    session.scalars.side_effect = scalars_query
    return session


def _request(
    *,
    headers: list[tuple[bytes, bytes]],
    body: bytes = b"{}",
    query_string: bytes = b"",
    raw_path: bytes | None = None,
    receive=None,
) -> Request:
    """Build a Starlette Request with one complete HTTP body frame."""
    scope: dict[str, object] = {
        "type": "http",
        "asgi": {"spec_version": "2.4"},
        "headers": headers,
        "query_string": query_string,
    }
    if raw_path is not None:
        scope["raw_path"] = raw_path
    return Request(
        scope,
        receive or AsyncMock(return_value={"type": "http.request", "body": body}),
    )


async def _collect_response(response) -> bytes:
    """Drive a RelayResponse ASGI callable and return streamed body bytes."""
    frames: list[dict[str, object]] = []

    async def send(message: dict[str, object]) -> None:
        frames.append(message)

    await response({"type": "http"}, _park_receive, send)
    return b"".join(
        frame["body"]
        for frame in frames
        if isinstance(frame.get("body"), (bytes, bytearray))
    )


async def test_team_seat_proxy_grant_enforces_binding_protocol_and_no_empty_fallback(
    monkeypatch,
):
    """A team seat grant binds seat, generation, exact model and protocol end-to-end."""
    monkeypatch.setenv("GE_WORKER_TASK_QA_API_URL", "https://app.example")
    cred = _credential(
        provider=CredentialProvider.OPENAI,
        tailnet_id=uuid4(),
        proxy_url=TAILNET_URL,
        proxy_models=["gpt-6-luna", "gpt-6-other"],
    )
    job = _job()
    binding = _binding()
    seat_row = SimpleNamespace(
        job_id=job.job_id,
        seat_name="lead",
        credential_id=cred.credential_id,
        binding=binding,
    )
    use = api_proxy.ProxyUse.team_seat(job, "lead", binding)
    assert use.kind == "team"
    assert use.subject == str(job.job_id)
    assert use.generation == "wf-gen-1"
    assert use.role == CredentialRole.AGENT.value
    assert use.seat == "lead"
    assert use.models == ("gpt-6-luna",)
    assert use.channel == "codex"
    assert use.protocol == "responses"

    material = api_proxy.proxy_material(cred, "client-secret", "codex", use)
    token = material.env["OPENAI_API_KEY"]
    assert token != "client-secret"
    assert (
        material.env["OPENAI_BASE_URL"]
        == f"https://app.example/api/cli-proxy/{cred.credential_id}/v1"
    )

    sent: list[object] = []

    @asynccontextmanager
    async def fake_peer(*args):
        try:
            yield httpx.MockTransport(upstream)
        finally:
            sent.append("closed")

    async def upstream(req: httpx.Request) -> httpx.Response:
        sent.append(req)
        return httpx.Response(200, stream=httpx.ByteStream(b'{"id":"resp_1"}'))

    monkeypatch.setattr(cli_proxy, "peer_transport", fake_peer)
    services = MagicMock()
    services.secrets.get = AsyncMock(
        side_effect=lambda ref: (
            "client-secret" if ref == cred.secret_ref else "tskey-auth-synthetic"
        )
    )
    session = _session_for(
        credential=cred,
        job=job,
        seat_credentials={(job.job_id, "lead"): seat_row},
    )

    response = await cli_proxy.cli_tailnet(
        _request(
            headers=[(b"authorization", f"Bearer {token}".encode())],
            body=b'{"model":"gpt-6-luna"}',
        ),
        session,
        services,
        cred.credential_id,
        "responses",
    )
    assert await _collect_response(response) == b'{"id":"resp_1"}'
    assert sent[-1] == "closed"

    with pytest.raises(HTTPException) as exc:
        await cli_proxy.cli_tailnet(
            _request(
                headers=[(b"authorization", f"Bearer {token}".encode())],
                body=b'{"model":"gpt-6-luna"}',
            ),
            session,
            services,
            cred.credential_id,
            "messages",
        )
    assert exc.value.status_code == 403

    with pytest.raises(HTTPException) as exc:
        await cli_proxy.cli_tailnet(
            _request(
                headers=[(b"authorization", f"Bearer {token}".encode())],
                body=b'{"model":"openai/gpt-6-luna"}',
            ),
            session,
            services,
            cred.credential_id,
            "responses",
        )
    assert exc.value.status_code == 403

    job.workflow_run_id = "wf-gen-2"
    with pytest.raises(HTTPException) as exc:
        await cli_proxy.cli_tailnet(
            _request(
                headers=[(b"authorization", f"Bearer {token}".encode())],
                body=b'{"model":"gpt-6-luna"}',
            ),
            session,
            services,
            cred.credential_id,
            "responses",
        )
    assert exc.value.status_code == 403


@pytest.mark.parametrize(
    ("provider", "harness", "protocol", "model", "expected_channel"),
    [
        ("anthropic", "claude-code", "messages", "claude-opus-5-5", "claude-code"),
        ("openai", "codex", "responses", "gpt-6-luna", "codex"),
        (
            "antigravity",
            "antigravity-cli",
            "openai",
            "gemini-3.8-flash",
            "antigravity-cli",
        ),
        ("xai", "grok-build", "chat_completions", "grok-4.7", "grok-build"),
        ("deepseek", "pi", "chat_completions", "deepseek-flash", "pi"),
        (
            "antigravity",
            "antigravity-cli",
            "gemini",
            "gemini-3.8-flash",
            "gemini-native",
        ),
        ("google", "gemini-cli", "gemini", "gemini-3.8-flash", "gemini-native"),
    ],
)
def test_team_seat_proxy_use_accepts_all_explicit_protocols(
    provider, harness, protocol, model, expected_channel
):
    """Every reviewed proxy harness and explicit Gemini binding builds cleanly."""
    job = _job()
    use = api_proxy.ProxyUse.team_seat(
        job,
        "worker-1",
        _binding(provider=provider, harness=harness, protocol=protocol, model=model),
    )
    assert (use.channel, use.protocol, use.models, use.seat, use.role) == (
        expected_channel,
        protocol,
        (model,),
        "worker-1",
        "agent",
    )


@pytest.mark.parametrize(
    ("job_kw", "seat_name", "binding_kw"),
    [
        ({"generation": None}, "lead", {}),
        ({"generation": "  "}, "lead", {}),
        ({}, "", {}),
        ({}, " lead ", {}),
        ({}, "lead", {"kind": "api_key"}),
        ({}, "lead", {"route": "byok"}),
        ({}, "lead", {"protocol": None}),
        ({}, "lead", {"protocol": "unknown"}),
        ({}, "lead", {"harness": "codex", "protocol": "messages"}),
        ({}, "lead", {"harness": "codex", "protocol": "chat_completions"}),
        (
            {},
            "lead",
            {"harness": "pi", "provider": "deepseek", "protocol": "responses"},
        ),
        (
            {},
            "lead",
            {
                "harness": "claude-code",
                "provider": "anthropic",
                "protocol": "responses",
            },
        ),
        ({}, "lead", {"harness": "codex", "provider": "openai", "protocol": "gemini"}),
        (
            {},
            "lead",
            {"harness": "antigravity-cli", "provider": "openai", "protocol": "gemini"},
        ),
        ({}, "lead", {"model": ""}),
        ({}, "lead", {"model": "openai/gpt-6-luna"}),
        ({}, "lead", {"model": "gpt..bad"}),
        (
            {},
            "lead",
            {
                "harness": "antigravity-cli",
                "provider": "antigravity",
                "protocol": "gemini",
                "model": "gemini:bad",
            },
        ),
    ],
)
def test_team_seat_proxy_use_fails_closed_on_invalid_inputs(
    job_kw, seat_name, binding_kw
):
    """Missing generation, seat, protocol or slashed model fails closed."""
    with pytest.raises(CredentialShapeRejected):
        api_proxy.ProxyUse.team_seat(_job(**job_kw), seat_name, _binding(**binding_kw))


def test_team_judge_refuses_run_only_harnesses_and_team_job_refuses_job_use():
    """Run-only harnesses cannot judge; team jobs cannot use ProxyUse.job."""
    job = _job()
    for provider, harness in (("xai", "grok-build"), ("deepseek", "pi")):
        with pytest.raises(CredentialShapeRejected):
            api_proxy.ProxyUse.team_judge(
                job,
                _binding(
                    provider=provider,
                    harness=harness,
                    protocol="chat_completions",
                    model="model-1",
                ),
            )
    with pytest.raises(CredentialShapeRejected):
        api_proxy.ProxyUse.job(job, CredentialRole.AGENT)


def test_public_team_proxy_keeps_client_key_inside_mediation(monkeypatch):
    """Public team proxies receive mediated API URLs and signed JWTs, never raw keys."""
    monkeypatch.setenv("GE_WORKER_TASK_QA_API_URL", "https://app.example")
    cred = _credential(provider=CredentialProvider.ANTHROPIC, tailnet_id=None)
    job = _job()
    use = api_proxy.ProxyUse.team_seat(
        job,
        "lead",
        _binding(
            provider="anthropic",
            harness="claude-code",
            protocol="messages",
            model="claude-opus-5-5",
        ),
    )
    material = api_proxy.proxy_material(cred, "raw-public-secret", "claude-code", use)
    assert (
        material.proxy_url == f"https://app.example/api/cli-proxy/{cred.credential_id}"
    )
    assert material.env["ANTHROPIC_BASE_URL"] == material.proxy_url
    assert material.env["ANTHROPIC_API_KEY"] != "raw-public-secret"
    assert "raw-public-secret" not in str(material.env)
    assert "raw-public-secret" not in repr(material)

    with pytest.raises(CredentialShapeRejected):
        api_proxy.proxy_material(cred, "raw-public-secret", "codex", use)

    bad_cred = _credential(
        provider=CredentialProvider.ANTHROPIC,
        tailnet_id=None,
        proxy_url="https://127.0.0.1/cli",
    )
    with pytest.raises(CredentialShapeRejected):
        api_proxy.proxy_key(bad_cred, "raw-public-secret", use)

    # Ordinary public caller remains direct and unchanged.
    ordinary = api_proxy.proxy_material(
        cred,
        "raw-public-secret",
        "claude-code",
        api_proxy.ProxyUse("review", "r1", ("claude-opus-5-5",)),
    )
    assert ordinary.env["ANTHROPIC_API_KEY"] == "raw-public-secret"
    assert ordinary.env["ANTHROPIC_BASE_URL"] == PUBLIC_URL


@pytest.mark.parametrize(
    (
        "provider",
        "harness",
        "protocol",
        "model",
        "allowed_ops",
        "forbidden_ops",
        "auth_header",
    ),
    [
        (
            CredentialProvider.ANTHROPIC,
            "claude-code",
            "messages",
            "claude-opus-5-5",
            ("messages", "messages/count_tokens"),
            ("responses", "responses/compact", "chat/completions", "completions"),
            ("x-api-key", "client-secret"),
        ),
        (
            CredentialProvider.OPENAI,
            "codex",
            "responses",
            "gpt-6-luna",
            ("responses", "responses/compact"),
            ("messages", "messages/count_tokens", "chat/completions", "completions"),
            ("authorization", "Bearer client-secret"),
        ),
        (
            CredentialProvider.XAI,
            "grok-build",
            "chat_completions",
            "grok-4.7",
            ("chat/completions",),
            ("messages", "responses", "responses/compact", "completions"),
            ("authorization", "Bearer client-secret"),
        ),
        (
            CredentialProvider.DEEPSEEK,
            "pi",
            "chat_completions",
            "deepseek-flash",
            ("chat/completions",),
            ("messages", "responses", "responses/compact", "completions"),
            ("authorization", "Bearer client-secret"),
        ),
        (
            CredentialProvider.ANTIGRAVITY,
            "antigravity-cli",
            "openai",
            "gemini-3.8-flash",
            ("chat/completions",),
            ("messages", "responses", "responses/compact", "completions"),
            ("authorization", "Bearer client-secret"),
        ),
    ],
)
async def test_team_relay_enforces_exact_v1_operations_per_protocol(
    monkeypatch,
    provider,
    harness,
    protocol,
    model,
    allowed_ops,
    forbidden_ops,
    auth_header,
):
    """Each signed team protocol reaches only its own v1 operations."""
    cred = _credential(
        provider=provider,
        tailnet_id=uuid4(),
        proxy_url=TAILNET_URL,
        proxy_models=[model],
    )
    job = _job()
    binding = _binding(
        provider=provider.value, harness=harness, protocol=protocol, model=model
    )
    seat_row = SimpleNamespace(
        job_id=job.job_id,
        seat_name="seat-a",
        credential_id=cred.credential_id,
        binding=binding,
    )
    token = api_proxy.proxy_key(
        cred, "client-secret", api_proxy.ProxyUse.team_seat(job, "seat-a", binding)
    )
    captured: list[httpx.Request] = []

    @asynccontextmanager
    async def fake_peer(*args):
        yield httpx.MockTransport(upstream)

    async def upstream(req: httpx.Request) -> httpx.Response:
        captured.append(req)
        return httpx.Response(200, stream=httpx.ByteStream(b'{"ok":true}'))

    monkeypatch.setattr(cli_proxy, "peer_transport", fake_peer)
    services = MagicMock()
    services.secrets.get = AsyncMock(
        side_effect=lambda ref: (
            "client-secret" if ref == cred.secret_ref else "tskey-auth-synthetic"
        )
    )
    session = _session_for(
        credential=cred,
        job=job,
        seat_credentials={(job.job_id, "seat-a"): seat_row},
    )
    body = json.dumps({"model": model}).encode()

    for op in allowed_ops:
        response = await cli_proxy.cli_tailnet(
            _request(
                headers=[(b"authorization", f"Bearer {token}".encode())],
                body=body,
            ),
            session,
            services,
            cred.credential_id,
            op,
        )
        assert await _collect_response(response) == b'{"ok":true}'
        assert captured[-1].url.path == f"/v1/{op}"
        assert captured[-1].headers[auth_header[0]] == auth_header[1]

    before = len(captured)
    for op in forbidden_ops:
        with pytest.raises(HTTPException) as exc:
            await cli_proxy.cli_tailnet(
                _request(
                    headers=[(b"authorization", f"Bearer {token}".encode())],
                    body=body,
                ),
                session,
                services,
                cred.credential_id,
                op,
            )
        assert exc.value.status_code == 403

    # Unknown operation still returns 404.
    with pytest.raises(HTTPException) as exc:
        await cli_proxy.cli_tailnet(
            _request(
                headers=[(b"authorization", f"Bearer {token}".encode())],
                body=body,
            ),
            session,
            services,
            cred.credential_id,
            "models",
        )
    assert exc.value.status_code == 404

    # Non-gemini team grant cannot reach native Gemini route.
    with pytest.raises(HTTPException) as exc:
        await cli_proxy.cli_gemini(
            _request(
                headers=[(b"x-goog-api-key", token.encode())],
                body=b'{"contents":[]}',
            ),
            session,
            services,
            cred.credential_id,
            f"{model}:generateContent",
        )
    assert exc.value.status_code == 403
    assert len(captured) == before


@pytest.mark.parametrize(
    ("action", "query", "content_type", "chunks"),
    [
        ("generateContent", b"", "application/json", [b'{"candidates":[]}']),
        (
            "streamGenerateContent",
            b"alt=sse",
            "text/event-stream",
            [b'data: {"text":"hi"}\n\n', b'data: {"done":true}\n\n'],
        ),
        ("countTokens", b"", "application/json", [b'{"totalTokens":42}']),
    ],
)
async def test_team_relay_native_gemini_actions_and_streaming(
    monkeypatch, action, query, content_type, chunks
):
    """Native Gemini proxy grants enforce model-in-URL, x-goog-api-key and SSE."""
    monkeypatch.setenv("GE_WORKER_TASK_QA_API_URL", "https://app.example")
    cred = _credential(
        provider=CredentialProvider.ANTIGRAVITY,
        tailnet_id=uuid4(),
        proxy_url=TAILNET_URL,
        proxy_models=["gemini-3.8-flash"],
    )
    job = _job()
    binding = _binding(
        provider="antigravity",
        harness="antigravity-cli",
        protocol="gemini",
        model="gemini-3.8-flash",
        version="1.4.2",
    )
    seat_row = SimpleNamespace(
        job_id=job.job_id,
        seat_name="agy-seat",
        credential_id=cred.credential_id,
        binding=binding,
    )
    use = api_proxy.ProxyUse.team_seat(job, "agy-seat", binding)
    material = api_proxy.proxy_material(
        cred, "gemini-proxy-key", "antigravity-cli", use
    )
    assert (
        material.env["GOOGLE_GEMINI_BASE_URL"]
        == f"https://app.example/api/cli-proxy/{cred.credential_id}"
    )
    token = material.env["GEMINI_API_KEY"]
    assert token != "gemini-proxy-key"

    captured: list[object] = []

    @asynccontextmanager
    async def fake_peer(*args):
        try:
            yield httpx.MockTransport(upstream)
        finally:
            captured.append("closed")

    class ChunkStream(httpx.AsyncByteStream):
        """Yield test response chunks asynchronously."""

        async def __aiter__(self):
            for part in chunks:
                yield part

    async def upstream(req: httpx.Request) -> httpx.Response:
        captured.append(req)
        return httpx.Response(
            200,
            headers={"content-type": content_type},
            stream=ChunkStream(),
        )

    monkeypatch.setattr(cli_proxy, "peer_transport", fake_peer)
    services = MagicMock()
    services.secrets.get = AsyncMock(
        side_effect=lambda ref: (
            "gemini-proxy-key" if ref == cred.secret_ref else "tskey-auth-synthetic"
        )
    )
    session = _session_for(
        credential=cred,
        job=job,
        seat_credentials={(job.job_id, "agy-seat"): seat_row},
    )

    response = await cli_proxy.cli_gemini(
        _request(
            headers=[(b"x-goog-api-key", token.encode())],
            body=b'{"contents":[{"parts":[{"text":"hello"}]}]}',
            query_string=query,
            raw_path=f"/cli-proxy/{cred.credential_id}/v1beta/models/gemini-3.8-flash:{action}".encode(),
        ),
        session,
        services,
        cred.credential_id,
        f"gemini-3.8-flash:{action}",
    )
    assert await _collect_response(response) == b"".join(chunks)
    req = captured[0]
    assert isinstance(req, httpx.Request)
    assert req.url.path == f"/v1beta/models/gemini-3.8-flash:{action}"
    assert req.headers["x-goog-api-key"] == "gemini-proxy-key"
    assert "authorization" not in req.headers
    if query:
        assert req.url.params["alt"] == "sse"
    assert captured[-1] == "closed"


async def test_team_relay_native_gemini_refuses_bad_urls_query_keys_and_cross_surface(
    monkeypatch,
):
    """Gemini route rejects ?key=, wrong models, encoded delimiters, gzip and /v1/."""
    cred = _credential(
        provider=CredentialProvider.ANTIGRAVITY,
        tailnet_id=uuid4(),
        proxy_url=TAILNET_URL,
        proxy_models=["gemini-3.8-flash", "gemini-other"],
    )
    job = _job()
    binding = _binding(
        provider="antigravity",
        harness="antigravity-cli",
        protocol="gemini",
        model="gemini-3.8-flash",
        version="1.4.2",
    )
    seat_row = SimpleNamespace(
        job_id=job.job_id,
        seat_name="agy-seat",
        credential_id=cred.credential_id,
        binding=binding,
    )
    token = api_proxy.proxy_key(
        cred, "gemini-proxy-key", api_proxy.ProxyUse.team_seat(job, "agy-seat", binding)
    )
    peer = MagicMock(side_effect=AssertionError("upstream must not be dialed"))
    monkeypatch.setattr(cli_proxy, "peer_transport", peer)
    services = MagicMock()
    services.secrets.get = AsyncMock(return_value="gemini-proxy-key")
    session = _session_for(
        credential=cred,
        job=job,
        seat_credentials={(job.job_id, "agy-seat"): seat_row},
    )

    # Query-string credentials and non-alt params rejected with 403.
    for qs in (
        b"key=abc",
        b"KEY=abc&alt=sse",
        b"access_token=abc",
        b"api_key=abc&alt=sse",
    ):
        with pytest.raises(HTTPException) as exc:
            await cli_proxy.cli_gemini(
                _request(
                    headers=[(b"x-goog-api-key", token.encode())],
                    body=b'{"contents":[]}',
                    query_string=qs,
                ),
                session,
                services,
                cred.credential_id,
                "gemini-3.8-flash:generateContent",
            )
        assert exc.value.status_code == 403

    # Unknown action, path traversal, and encoded delimiter rejected with 404.
    for path_seg, raw in (
        ("gemini-3.8-flash:embedContent", None),
        ("gemini-3.8-flash", None),
        ("a/gemini-3.8-flash:generateContent", None),
        ("gemini..bad:generateContent", None),
        (
            "gemini-3.8-flash:generateContent",
            b"/cli-proxy/id/v1beta/models/gemini-3.8-flash%3agenerateContent",
        ),
        (
            "gemini-3.8-flash:generateContent",
            b"/cli-proxy/id/v1beta/models/foo%2fgemini-3.8-flash:generateContent",
        ),
    ):
        with pytest.raises(HTTPException) as exc:
            await cli_proxy.cli_gemini(
                _request(
                    headers=[(b"x-goog-api-key", token.encode())],
                    body=b'{"contents":[]}',
                    raw_path=raw,
                ),
                session,
                services,
                cred.credential_id,
                path_seg,
            )
        assert exc.value.status_code == 404

    # Wrong URL model, mismatched body model, and gzip/non-JSON body return 403.
    for model_seg, body in (
        ("gemini-other:generateContent", b'{"contents":[]}'),
        (
            "gemini-3.8-flash:generateContent",
            b'{"model":"gemini-other","contents":[]}',
        ),
        (
            "gemini-3.8-flash:generateContent",
            gzip.compress(b'{"contents":[]}', compresslevel=0, mtime=0),
        ),
        ("gemini-3.8-flash:generateContent", b"not-json"),
    ):
        with pytest.raises(HTTPException) as exc:
            await cli_proxy.cli_gemini(
                _request(
                    headers=[(b"x-goog-api-key", token.encode())],
                    body=body,
                ),
                session,
                services,
                cred.credential_id,
                model_seg,
            )
        assert exc.value.status_code == 403

    # Gemini grant cannot call /v1/chat/completions.
    with pytest.raises(HTTPException) as exc:
        await cli_proxy.cli_tailnet(
            _request(
                headers=[(b"authorization", f"Bearer {token}".encode())],
                body=b'{"model":"gemini-3.8-flash"}',
            ),
            session,
            services,
            cred.credential_id,
            "chat/completions",
        )
    assert exc.value.status_code == 403

    # An ordinary grant reaches /v1beta/models/... for its own model alone.
    ordinary_token = api_proxy.proxy_key(
        cred,
        "gemini-proxy-key",
        api_proxy.ProxyUse("review", "r1", ("gemini-3.8-flash",)),
    )
    with pytest.raises(HTTPException) as exc:
        await cli_proxy.cli_gemini(
            _request(
                headers=[(b"x-goog-api-key", ordinary_token.encode())],
                body=b'{"contents":[]}',
            ),
            session,
            services,
            cred.credential_id,
            "gemini-other:generateContent",
        )
    assert exc.value.status_code == 403
    peer.assert_not_called()


@pytest.mark.parametrize(
    ("resolved_ip", "expected_host_url"),
    [
        ("1.1.1.1", "https://1.1.1.1/cli/v1/responses"),
        ("2606:4700:4700::1111", "https://[2606:4700:4700::1111]/cli/v1/responses"),
    ],
)
async def test_public_team_target_pins_checked_ip_with_sni_and_closes_on_disconnect(
    monkeypatch, resolved_ip, expected_host_url
):
    """Mediated public proxies resolve DNS, pin IP + Host + SNI, and clean up."""
    cred = _credential(
        provider=CredentialProvider.OPENAI,
        tailnet_id=None,
        proxy_url=PUBLIC_URL,
        proxy_models=["gpt-6-luna"],
    )
    job = _job()
    binding = _binding()
    seat_row = SimpleNamespace(
        job_id=job.job_id,
        seat_name="lead",
        credential_id=cred.credential_id,
        binding=binding,
    )
    token = api_proxy.proxy_key(
        cred, "public-client-key", api_proxy.ProxyUse.team_seat(job, "lead", binding)
    )
    monkeypatch.setattr(
        api_proxy.SystemResolver, "resolve", AsyncMock(return_value=[resolved_ip])
    )
    sent: list[httpx.Request] = []
    closed: list[bool] = []

    class FakePublicTransport(httpx.MockTransport):
        """Record close calls alongside captured HTTPX requests."""

        async def aclose(self) -> None:
            closed.append(True)
            await super().aclose()

    async def upstream(req: httpx.Request) -> httpx.Response:
        sent.append(req)
        return httpx.Response(200, stream=httpx.ByteStream(b'{"id":"ok"}'))

    monkeypatch.setattr(
        cli_proxy.httpx,
        "AsyncHTTPTransport",
        lambda **kwargs: FakePublicTransport(upstream),
    )
    services = MagicMock()
    services.secrets.get = AsyncMock(return_value="public-client-key")
    session = _session_for(
        credential=cred,
        job=job,
        seat_credentials={(job.job_id, "lead"): seat_row},
    )

    response = await cli_proxy.cli_tailnet(
        _request(
            headers=[(b"authorization", f"Bearer {token}".encode())],
            body=b'{"model":"gpt-6-luna"}',
        ),
        session,
        services,
        cred.credential_id,
        "responses",
    )
    assert await _collect_response(response) == b'{"id":"ok"}'
    assert str(sent[0].url) == expected_host_url
    assert sent[0].headers["host"] == "proxy.example.com"
    assert sent[0].extensions["sni_hostname"] == "proxy.example.com"
    assert sent[0].headers["authorization"] == "Bearer public-client-key"
    assert closed == [True]

    # Disconnect mid-stream still closes the transport.
    response2 = await cli_proxy.cli_tailnet(
        _request(
            headers=[(b"authorization", f"Bearer {token}".encode())],
            body=b'{"model":"gpt-6-luna"}',
        ),
        session,
        services,
        cred.credential_id,
        "responses",
    )
    with pytest.raises(RuntimeError, match="client gone"):
        await response2(
            {"type": "http"},
            _park_receive,
            AsyncMock(side_effect=RuntimeError("client gone")),
        )
    assert closed == [True, True]


async def test_public_team_target_rejects_private_dns_and_ordinary_public_calls(
    monkeypatch,
):
    """Mixed/private DNS answers fail closed (502); ordinary public grants fail 403."""
    cred = _credential(
        provider=CredentialProvider.OPENAI,
        tailnet_id=None,
        proxy_url=PUBLIC_URL,
        proxy_models=["gpt-6-luna"],
    )
    job = _job()
    binding = _binding()
    seat_row = SimpleNamespace(
        job_id=job.job_id,
        seat_name="lead",
        credential_id=cred.credential_id,
        binding=binding,
    )
    token = api_proxy.proxy_key(
        cred, "public-client-key", api_proxy.ProxyUse.team_seat(job, "lead", binding)
    )
    monkeypatch.setattr(
        api_proxy.SystemResolver,
        "resolve",
        AsyncMock(return_value=["1.1.1.1", "10.0.0.1"]),
    )
    dial = MagicMock(side_effect=AssertionError("private DNS must not dial"))
    monkeypatch.setattr(cli_proxy.httpx, "AsyncHTTPTransport", dial)
    services = MagicMock()
    services.secrets.get = AsyncMock(return_value="public-client-key")
    session = _session_for(
        credential=cred,
        job=job,
        seat_credentials={(job.job_id, "lead"): seat_row},
    )

    with pytest.raises(HTTPException) as exc:
        await cli_proxy.cli_tailnet(
            _request(
                headers=[(b"authorization", f"Bearer {token}".encode())],
                body=b'{"model":"gpt-6-luna"}',
            ),
            session,
            services,
            cred.credential_id,
            "responses",
        )
    assert exc.value.status_code == 502
    dial.assert_not_called()

    # Ordinary non-team grant or junk token on a public credential is refused
    # (403) before reading the secret store.
    services.secrets.get.reset_mock()
    forged_ordinary = signed_tokens.mint_without_expiry(
        json.dumps(
            {
                "kind": "review",
                "subject": "r1",
                "models": ["gpt-6-luna"],
                "generation": None,
            }
        ),
        "cli-proxy",
        api_proxy.proxy_signing_key(cred, "public-client-key"),
        {},
    )
    for bad_token in (forged_ordinary, "not-even-a-jwt"):
        with pytest.raises(HTTPException) as exc:
            await cli_proxy.cli_tailnet(
                _request(
                    headers=[(b"authorization", f"Bearer {bad_token}".encode())],
                    body=b'{"model":"gpt-6-luna"}',
                ),
                session,
                services,
                cred.credential_id,
                "responses",
            )
        assert exc.value.status_code == 403
    services.secrets.get.assert_not_awaited()

    # Credential-bearing query params are refused on mediated v1 team requests too.
    monkeypatch.setattr(
        api_proxy.SystemResolver, "resolve", AsyncMock(return_value=["1.1.1.1"])
    )
    for qs in (b"access_token=bad", b"api_key=bad", b"key=bad"):
        with pytest.raises(HTTPException) as exc:
            await cli_proxy.cli_tailnet(
                _request(
                    headers=[(b"authorization", f"Bearer {token}".encode())],
                    body=b'{"model":"gpt-6-luna"}',
                    query_string=qs,
                ),
                session,
                services,
                cred.credential_id,
                "responses",
            )
        assert exc.value.status_code == 403
    dial.assert_not_called()


@pytest.mark.parametrize(
    "case",
    [
        "cross-seat-missing",
        "cross-seat-other-cred",
        "cross-seat-other-model",
        "cross-seat-other-protocol",
        "empty-models-forged",
        "cancelled-job",
        "finished-job",
        "owner-mismatch",
        "rotated-secret-ref",
        "rotated-secret-value",
        "relinked-tailnet",
        "changed-url",
    ],
)
async def test_team_relay_refuses_cross_seat_rotation_cancellation_and_empty_models(
    monkeypatch, case
):
    """Every security boundary violation fails closed with 403 before dialing."""
    cred = _credential(
        provider=CredentialProvider.OPENAI,
        tailnet_id=uuid4(),
        proxy_url=TAILNET_URL,
        proxy_models=["gpt-6-luna", "gpt-6-other"],
    )
    job = _job()
    binding = _binding()
    seat_row = SimpleNamespace(
        job_id=job.job_id,
        seat_name="lead",
        credential_id=cred.credential_id,
        binding=dict(binding),
    )
    token = api_proxy.proxy_key(
        cred, "client-secret", api_proxy.ProxyUse.team_seat(job, "lead", binding)
    )
    seat_map = {(job.job_id, "lead"): seat_row}
    secret_value = "client-secret"

    if case == "cross-seat-missing":
        seat_map = {}
    elif case == "cross-seat-other-cred":
        seat_row.credential_id = uuid4()
    elif case == "cross-seat-other-model":
        seat_row.binding["model"] = "gpt-6-other"
    elif case == "cross-seat-other-protocol":
        seat_row.binding = _binding(
            provider="openai", harness="codex", protocol="responses", model="gpt-6-luna"
        )
        seat_row.binding["protocol"] = "chat_completions"
    elif case == "empty-models-forged":
        # Even if signed with the right key and row.proxy_models lists gpt-6-luna,
        # team grants NEVER fall back to row.proxy_models.
        token = signed_tokens.mint_without_expiry(
            json.dumps(
                {
                    "kind": "team",
                    "subject": str(job.job_id),
                    "models": [],
                    "generation": "wf-gen-1",
                    "role": "agent",
                    "seat": "lead",
                    "channel": "codex",
                    "protocol": "responses",
                }
            ),
            "cli-proxy",
            api_proxy.proxy_signing_key(cred, "client-secret"),
            {},
        )
    elif case == "cancelled-job":
        job.cancel_requested_at = object()
    elif case == "finished-job":
        job.status = RunStatus.SUCCEEDED
    elif case == "owner-mismatch":
        job.submitted_by = "someone-else"
    elif case == "rotated-secret-ref":
        cred.secret_ref = "vault/proxy-v2"
    elif case == "rotated-secret-value":
        secret_value = "client-secret-v2"
    elif case == "relinked-tailnet":
        cred.tailnet_id = uuid4()
    elif case == "changed-url":
        cred.proxy_url = "https://other.example.ts.net"

    peer = MagicMock(side_effect=AssertionError("must not dial"))
    monkeypatch.setattr(cli_proxy, "peer_transport", peer)
    services = MagicMock()
    services.secrets.get = AsyncMock(return_value=secret_value)
    session = _session_for(credential=cred, job=job, seat_credentials=seat_map)

    with pytest.raises(HTTPException) as exc:
        await cli_proxy.cli_tailnet(
            _request(
                headers=[(b"authorization", f"Bearer {token}".encode())],
                body=b'{"model":"gpt-6-luna"}',
            ),
            session,
            services,
            cred.credential_id,
            "responses",
        )
    assert exc.value.status_code == 403
    peer.assert_not_called()


@pytest.mark.parametrize("change", ["cancel", "generation", "binding", "rotate"])
async def test_team_gemini_relay_honors_mid_upload_changes(monkeypatch, change):
    """Post-upload re-verification blocks changes committed during upload."""
    cred = _credential(
        provider=CredentialProvider.ANTIGRAVITY,
        tailnet_id=uuid4(),
        proxy_url=TAILNET_URL,
        proxy_models=["gemini-3.8-flash"],
    )
    job = _job()
    binding = _binding(
        provider="antigravity",
        harness="antigravity-cli",
        protocol="gemini",
        model="gemini-3.8-flash",
        version="1.4.2",
    )
    seat_row = SimpleNamespace(
        job_id=job.job_id,
        seat_name="agy-seat",
        credential_id=cred.credential_id,
        binding=dict(binding),
    )
    token = api_proxy.proxy_key(
        cred, "gemini-key", api_proxy.ProxyUse.team_seat(job, "agy-seat", binding)
    )
    peer = MagicMock(side_effect=AssertionError("must not dial after change"))
    monkeypatch.setattr(cli_proxy, "peer_transport", peer)
    services = MagicMock()
    services.secrets.get = AsyncMock(return_value="gemini-key")
    session = _session_for(
        credential=cred,
        job=job,
        seat_credentials={(job.job_id, "agy-seat"): seat_row},
    )

    async def mutate_during_upload():
        if change == "cancel":
            job.cancel_requested_at = object()
        elif change == "generation":
            job.workflow_run_id = "wf-gen-2"
        elif change == "binding":
            seat_row.binding["model"] = "gemini-other"
        else:
            services.secrets.get.return_value = "gemini-key-rotated"
        return {"type": "http.request", "body": b'{"contents":[]}'}

    with pytest.raises(HTTPException) as exc:
        await cli_proxy.cli_gemini(
            _request(
                headers=[(b"x-goog-api-key", token.encode())],
                receive=mutate_during_upload,
            ),
            session,
            services,
            cred.credential_id,
            "gemini-3.8-flash:generateContent",
        )
    assert exc.value.status_code == 403
    peer.assert_not_called()


async def test_team_gemini_relay_handles_full_spool_and_compressed_upstream(
    monkeypatch,
):
    """ENOSPC returns 507 and compressed upstream returns 502 with cleanup."""
    cred = _credential(
        provider=CredentialProvider.ANTIGRAVITY,
        tailnet_id=uuid4(),
        proxy_url=TAILNET_URL,
        proxy_models=["gemini-3.8-flash"],
    )
    job = _job()
    binding = _binding(
        provider="antigravity",
        harness="antigravity-cli",
        protocol="gemini",
        model="gemini-3.8-flash",
        version="1.4.2",
    )
    seat_row = SimpleNamespace(
        job_id=job.job_id,
        seat_name="agy-seat",
        credential_id=cred.credential_id,
        binding=binding,
    )
    token = api_proxy.proxy_key(
        cred, "gemini-key", api_proxy.ProxyUse.team_seat(job, "agy-seat", binding)
    )
    services = MagicMock()
    services.secrets.get = AsyncMock(
        side_effect=lambda ref: (
            "gemini-key" if ref == cred.secret_ref else "tskey-auth-synthetic"
        )
    )
    session = _session_for(
        credential=cred,
        job=job,
        seat_credentials={(job.job_id, "agy-seat"): seat_row},
    )

    # Full spool -> 507.
    spool = MagicMock()
    spool.__aenter__.return_value.write = AsyncMock(
        side_effect=OSError(errno.ENOSPC, "full")
    )
    with monkeypatch.context() as patch:
        patch.setattr(cli_proxy.anyio, "TemporaryFile", MagicMock(return_value=spool))
        with pytest.raises(HTTPException) as exc:
            await cli_proxy.cli_gemini(
                _request(
                    headers=[(b"x-goog-api-key", token.encode())],
                    body=b'{"contents":[]}',
                ),
                session,
                services,
                cred.credential_id,
                "gemini-3.8-flash:generateContent",
            )
        assert exc.value.status_code == 507
        spool.__aexit__.assert_awaited_once()

    # Compressed upstream -> 502 and closes lease.
    closed: list[bool] = []

    @asynccontextmanager
    async def fake_peer(*args):
        try:
            yield httpx.MockTransport(
                lambda req: httpx.Response(
                    200,
                    headers={"content-encoding": "gzip"},
                    stream=httpx.ByteStream(gzip.compress(b"{}")),
                )
            )
        finally:
            closed.append(True)

    monkeypatch.setattr(cli_proxy, "peer_transport", fake_peer)
    with pytest.raises(HTTPException) as exc:
        await cli_proxy.cli_gemini(
            _request(
                headers=[(b"x-goog-api-key", token.encode())],
                body=b'{"contents":[]}',
            ),
            session,
            services,
            cred.credential_id,
            "gemini-3.8-flash:generateContent",
        )
    assert exc.value.status_code == 502
    assert closed == [True]


@pytest.mark.parametrize(
    (
        "provider",
        "judge_selector",
        "harness",
        "protocol",
        "env_model",
        "exact_model",
        "op",
    ),
    [
        (
            CredentialProvider.ANTHROPIC,
            "claude-code",
            "claude-code",
            "messages",
            "claude-haiku-5-5",
            "claude-haiku-5-5",
            "messages",
        ),
        (
            CredentialProvider.OPENAI,
            "codex",
            "codex",
            "responses",
            "openai/gpt-6-luna",
            "gpt-6-luna",
            "responses",
        ),
        (
            CredentialProvider.ANTIGRAVITY,
            "agy",
            "antigravity-cli",
            "gemini",
            "gemini-api://gemini-3.8-flash",
            "gemini-3.8-flash",
            "generateContent",
        ),
    ],
)
async def test_team_judge_proxy_grant_enforces_independent_judge_binding(
    monkeypatch,
    provider,
    judge_selector,
    harness,
    protocol,
    env_model,
    exact_model,
    op,
):
    """Team judge grants verify JobCredential(JUDGE) + JobEnv, never seats."""
    cred = _credential(
        provider=provider,
        tailnet_id=uuid4(),
        proxy_url=TAILNET_URL,
        proxy_models=[exact_model],
    )
    job = _job()
    binding = _binding(
        provider=provider.value,
        harness=harness,
        protocol=protocol,
        model=exact_model,
    )
    use = api_proxy.ProxyUse.team_judge(job, binding)
    assert use.role == CredentialRole.JUDGE.value and use.seat is None
    token = api_proxy.proxy_key(cred, "judge-secret", use)
    judge_row = SimpleNamespace(
        job_id=job.job_id,
        role=CredentialRole.JUDGE,
        credential_id=cred.credential_id,
    )
    env_rows = [
        SimpleNamespace(name="REWARDKIT_JUDGE", value=judge_selector),
        SimpleNamespace(name="REWARDKIT_MODEL", value=env_model),
    ]

    @asynccontextmanager
    async def fake_peer(*args):
        yield httpx.MockTransport(
            lambda req: httpx.Response(200, stream=httpx.ByteStream(b'{"ok":true}'))
        )

    monkeypatch.setattr(cli_proxy, "peer_transport", fake_peer)
    services = MagicMock()
    services.secrets.get = AsyncMock(
        side_effect=lambda ref: (
            "judge-secret" if ref == cred.secret_ref else "tskey-auth-synthetic"
        )
    )
    session = _session_for(
        credential=cred,
        job=job,
        judge_credential=judge_row,
        job_env=env_rows,
    )

    if protocol == "gemini":
        resp = await cli_proxy.cli_gemini(
            _request(
                headers=[(b"x-goog-api-key", token.encode())],
                body=b'{"contents":[]}',
            ),
            session,
            services,
            cred.credential_id,
            f"{exact_model}:{op}",
        )
    else:
        resp = await cli_proxy.cli_tailnet(
            _request(
                headers=[(b"authorization", f"Bearer {token}".encode())],
                body=json.dumps({"model": exact_model}).encode(),
            ),
            session,
            services,
            cred.credential_id,
            op,
        )
    assert await _collect_response(resp) == b'{"ok":true}'

    # Swapped judge credential or mismatched REWARDKIT_MODEL is refused (403).
    judge_row.credential_id = uuid4()
    with pytest.raises(HTTPException) as exc:
        if protocol == "gemini":
            await cli_proxy.cli_gemini(
                _request(
                    headers=[(b"x-goog-api-key", token.encode())],
                    body=b'{"contents":[]}',
                ),
                session,
                services,
                cred.credential_id,
                f"{exact_model}:{op}",
            )
        else:
            await cli_proxy.cli_tailnet(
                _request(
                    headers=[(b"authorization", f"Bearer {token}".encode())],
                    body=json.dumps({"model": exact_model}).encode(),
                ),
                session,
                services,
                cred.credential_id,
                op,
            )
    assert exc.value.status_code == 403

    judge_row.credential_id = cred.credential_id
    env_rows[1].value = f"other-provider/{exact_model}"
    with pytest.raises(HTTPException) as exc:
        if protocol == "gemini":
            await cli_proxy.cli_gemini(
                _request(
                    headers=[(b"x-goog-api-key", token.encode())],
                    body=b'{"contents":[]}',
                ),
                session,
                services,
                cred.credential_id,
                f"{exact_model}:{op}",
            )
        else:
            await cli_proxy.cli_tailnet(
                _request(
                    headers=[(b"authorization", f"Bearer {token}".encode())],
                    body=json.dumps({"model": exact_model}).encode(),
                ),
                session,
                services,
                cred.credential_id,
                op,
            )
    assert exc.value.status_code == 403


def test_ordinary_proxy_use_and_inert_team_lane_boundary_preserved():
    """Ordinary ProxyUse.job keeps 4 fields and supports_team_harness stays False."""
    cred = _credential(
        provider=CredentialProvider.OPENAI, tailnet_id=uuid4(), proxy_url=TAILNET_URL
    )
    single_job = SimpleNamespace(
        job_id=uuid4(),
        workflow_run_id="wf-single",
        harbor_job_config={"agents": [{"name": "codex", "model_name": "openai/gpt-6"}]},
        env=[],
    )
    use = api_proxy.ProxyUse.job(single_job, CredentialRole.AGENT)
    token = api_proxy.proxy_key(cred, "secret", use)
    claims = signed_tokens.verified(
        token, api_proxy.proxy_signing_key(cred, "secret"), "cli-proxy", ["sub", "jti"]
    )
    assert set(json.loads(claims["sub"]).keys()) == {
        "kind",
        "subject",
        "models",
        "generation",
    }
    assert not any(lane.supports_team_harness for lane in EXECUTION_LANES)


async def test_resolve_job_credentials_keeps_non_proxy_team_judges_working(
    monkeypatch,
):
    """resolve_job_credentials evaluates ProxyUse.job lazily only for API_PROXY."""
    from datetime import UTC, datetime

    from ge_api.services import credentials

    team_job = _job(
        env=[
            SimpleNamespace(name="REWARDKIT_JUDGE", value="claude-code"),
            SimpleNamespace(name="REWARDKIT_MODEL", value="claude-haiku-5-5"),
        ]
    )
    api_key_row = SimpleNamespace(
        credential_id=uuid4(),
        user_id="owner",
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        label="anth-key",
    )
    monkeypatch.setattr(
        credentials,
        "_runnable_secret",
        AsyncMock(return_value=(api_key_row, "sk-ant-valid-key", datetime.now(UTC))),
    )
    monkeypatch.setattr(credentials, "record_credential_use", AsyncMock())
    resolved = await credentials.resolve_job_credentials(
        AsyncMock(),
        MagicMock(),
        bindings={CredentialRole.JUDGE: api_key_row.credential_id},
        user_id="owner",
        job=team_job,
    )
    assert resolved[CredentialRole.JUDGE].env["ANTHROPIC_API_KEY"] == "sk-ant-valid-key"

    # An API_PROXY judge through legacy resolve_job_credentials fails with
    # CredentialUnusable (caught by the worker) rather than leaking a raw key.
    proxy_row = _credential(
        provider=CredentialProvider.ANTHROPIC, tailnet_id=None, proxy_url=PUBLIC_URL
    )
    proxy_row.label = "anth-proxy"
    monkeypatch.setattr(
        credentials,
        "_runnable_secret",
        AsyncMock(return_value=(proxy_row, "public-proxy-key", datetime.now(UTC))),
    )
    with pytest.raises(credentials.CredentialUnusable, match="team proxy grant"):
        await credentials.resolve_job_credentials(
            AsyncMock(),
            MagicMock(),
            bindings={CredentialRole.JUDGE: proxy_row.credential_id},
            user_id="owner",
            job=team_job,
        )


async def test_native_gemini_rejects_unpaired_harness_and_provider(monkeypatch):
    """Native Gemini binds antigravity-cli->antigravity and gemini-cli->google."""
    job = _job()
    for provider, harness in (
        ("google", "antigravity-cli"),
        ("antigravity", "gemini-cli"),
    ):
        with pytest.raises(CredentialShapeRejected):
            api_proxy.ProxyUse.team_seat(
                job,
                "agy",
                _binding(
                    provider=provider,
                    harness=harness,
                    protocol="gemini",
                    model="gemini-3.8-flash",
                ),
            )

    monkeypatch.setenv("GE_WORKER_TASK_QA_API_URL", "https://app.example")
    google_cred = _credential(
        provider=CredentialProvider.GOOGLE,
        tailnet_id=uuid4(),
        proxy_url=TAILNET_URL,
        proxy_models=["gemini-3.8-flash"],
    )
    google_use = api_proxy.ProxyUse.team_judge(
        job,
        _binding(
            provider="google",
            harness="gemini-cli",
            protocol="gemini",
            model="gemini-3.8-flash",
        ),
    )
    with pytest.raises(CredentialShapeRejected):
        api_proxy.proxy_material(
            google_cred, "gem-secret", "antigravity-cli", google_use
        )

    # Judge relay must also reject REWARDKIT_JUDGE=agy with a GOOGLE credential.
    token = api_proxy.proxy_key(google_cred, "gem-secret", google_use)
    judge_row = SimpleNamespace(
        job_id=job.job_id,
        role=CredentialRole.JUDGE,
        credential_id=google_cred.credential_id,
    )
    env_rows = [
        SimpleNamespace(name="REWARDKIT_JUDGE", value="agy"),
        SimpleNamespace(name="REWARDKIT_MODEL", value="gemini-api://gemini-3.8-flash"),
    ]
    peer = MagicMock(side_effect=AssertionError("mismatched judge must not dial"))
    monkeypatch.setattr(cli_proxy, "peer_transport", peer)
    services = MagicMock()
    services.secrets.get = AsyncMock(return_value="gem-secret")
    session = _session_for(
        credential=google_cred,
        job=job,
        judge_credential=judge_row,
        job_env=env_rows,
    )
    with pytest.raises(HTTPException) as exc:
        await cli_proxy.cli_gemini(
            _request(
                headers=[(b"x-goog-api-key", token.encode())],
                body=b'{"contents":[]}',
            ),
            session,
            services,
            google_cred.credential_id,
            "gemini-3.8-flash:generateContent",
        )
    assert exc.value.status_code == 403
    peer.assert_not_called()


@pytest.mark.parametrize("qs", [b"access_token=bad", b"api_key=bad", b"key=bad"])
async def test_v1_team_query_credentials_rejected_before_spooling(monkeypatch, qs):
    """Mediated v1 team requests refuse credential query params before upload."""
    cred = _credential(
        provider=CredentialProvider.OPENAI,
        tailnet_id=uuid4(),
        proxy_url=TAILNET_URL,
        proxy_models=["gpt-6-luna"],
    )
    job = _job()
    binding = _binding()
    seat_row = SimpleNamespace(
        job_id=job.job_id,
        seat_name="lead",
        credential_id=cred.credential_id,
        binding=binding,
    )
    token = api_proxy.proxy_key(
        cred, "client-secret", api_proxy.ProxyUse.team_seat(job, "lead", binding)
    )
    receive = AsyncMock(
        side_effect=AssertionError("request body must not be read before 403")
    )
    services = MagicMock()
    services.secrets.get = AsyncMock(return_value="client-secret")
    session = _session_for(
        credential=cred,
        job=job,
        seat_credentials={(job.job_id, "lead"): seat_row},
    )
    with pytest.raises(HTTPException) as exc:
        await cli_proxy.cli_tailnet(
            _request(
                headers=[(b"authorization", f"Bearer {token}".encode())],
                query_string=qs,
                receive=receive,
            ),
            session,
            services,
            cred.credential_id,
            "responses",
        )
    assert exc.value.status_code == 403
    receive.assert_not_awaited()


@pytest.mark.parametrize(
    ("surface", "body"),
    [
        ("gemini", b'{"contents":[]} garbage'),
        ("gemini", b'{"contents":[]} 123'),
        ("v1", b'{"model":"gpt-6-luna"} garbage'),
        ("v1", b'{"model":"gpt-6-luna"} 123'),
    ],
)
async def test_json_body_scanner_rejects_trailing_non_whitespace_bytes(
    monkeypatch, surface, body
):
    """Spool scanner rejects trailing non-whitespace bytes after the root object."""
    if surface == "gemini":
        cred = _credential(
            provider=CredentialProvider.ANTIGRAVITY,
            tailnet_id=uuid4(),
            proxy_url=TAILNET_URL,
            proxy_models=["gemini-3.8-flash"],
        )
        binding = _binding(
            provider="antigravity",
            harness="antigravity-cli",
            protocol="gemini",
            model="gemini-3.8-flash",
            version="1.4.2",
        )
        seat = "agy"
    else:
        cred = _credential(
            provider=CredentialProvider.OPENAI,
            tailnet_id=uuid4(),
            proxy_url=TAILNET_URL,
            proxy_models=["gpt-6-luna"],
        )
        binding = _binding()
        seat = "lead"
    job = _job()
    seat_row = SimpleNamespace(
        job_id=job.job_id,
        seat_name=seat,
        credential_id=cred.credential_id,
        binding=binding,
    )
    token = api_proxy.proxy_key(
        cred, "client-secret", api_proxy.ProxyUse.team_seat(job, seat, binding)
    )
    peer = MagicMock(side_effect=AssertionError("trailing garbage must not dial"))
    monkeypatch.setattr(cli_proxy, "peer_transport", peer)
    services = MagicMock()
    services.secrets.get = AsyncMock(return_value="client-secret")
    session = _session_for(
        credential=cred,
        job=job,
        seat_credentials={(job.job_id, seat): seat_row},
    )
    with pytest.raises(HTTPException) as exc:
        if surface == "gemini":
            await cli_proxy.cli_gemini(
                _request(
                    headers=[(b"x-goog-api-key", token.encode())],
                    body=body,
                ),
                session,
                services,
                cred.credential_id,
                "gemini-3.8-flash:generateContent",
            )
        else:
            await cli_proxy.cli_tailnet(
                _request(
                    headers=[(b"authorization", f"Bearer {token}".encode())],
                    body=body,
                ),
                session,
                services,
                cred.credential_id,
                "responses",
            )
    assert exc.value.status_code == 403
    peer.assert_not_called()


def _antigravity_seat(model: str, *, provider=CredentialProvider.ANTIGRAVITY):
    """One proxy key and a running seat whose login was issued for *model*."""
    cred = _credential(
        provider=provider,
        tailnet_id=uuid4(),
        proxy_url=TAILNET_URL,
        proxy_models=[model],
    )
    job = _job()
    antigravity = provider is CredentialProvider.ANTIGRAVITY
    binding = _binding(
        provider=provider.value,
        protocol="openai" if antigravity else "responses",
        harness="antigravity-cli" if antigravity else "codex",
        model=model,
    )
    seat = SimpleNamespace(
        job_id=job.job_id,
        seat_name="agy",
        credential_id=cred.credential_id,
        binding=binding,
    )
    use = api_proxy.ProxyUse.team_seat(job, "agy", binding)
    session = _session_for(
        credential=cred, job=job, seat_credentials={(job.job_id, "agy"): seat}
    )
    return cred, job, session, api_proxy.proxy_key(cred, "client-secret", use)


async def _relay_body(monkeypatch, cred, session, token, parts, operation):
    """Send *parts* through the relay and return the bytes the proxy received."""
    received: list[httpx.Request] = []

    async def upstream(req: httpx.Request) -> httpx.Response:
        """Keep the forwarded request, read to its end."""
        await req.aread()
        received.append(req)
        return httpx.Response(200, stream=httpx.ByteStream(b"{}"))

    @asynccontextmanager
    async def peer(*_args):
        """Stand in for the private network."""
        yield httpx.MockTransport(upstream)

    monkeypatch.setattr(cli_proxy, "peer_transport", peer)
    services = MagicMock()
    services.secrets.get = AsyncMock(
        side_effect=lambda ref: "client-secret" if ref == cred.secret_ref else "ts"
    )
    receive = AsyncMock(
        side_effect=[
            {"type": "http.request", "body": part, "more_body": i + 1 < len(parts)}
            for i, part in enumerate(parts)
        ]
    )
    length = str(sum(map(len, parts))).encode()
    headers = [(b"authorization", f"Bearer {token}".encode())]
    response = await cli_proxy.cli_tailnet(
        _request(headers=[*headers, (b"content-length", length)], receive=receive),
        session,
        services,
        cred.credential_id,
        operation,
    )
    await _collect_response(response)
    (request,) = received
    return request


@pytest.mark.parametrize(
    "issued,parts,forwarded",
    [
        # What agy 1.6.3 and 1.6.4 send for the two seats of the 24 Dec run.
        (
            "gemini-4-neon-high",
            [b'{"model":"gemini-4-neon","reasoning_effort":"high","messages":[]}'],
            b'{"model":"gemini-4-neon-high","reasoning_effort":"high","messages":[]}',
        ),
        (
            "gemini-helium-high",
            [b'{"model":"gemini-helium","reasoning_effort":"high"}'],
            b'{"model":"gemini-helium-high","reasoning_effort":"high"}',
        ),
        # agy sends no effort for a level it does not know.
        (
            "gemini-4-neon-xhigh",
            [b'{"model":"gemini-4-neon","stream":true}'],
            b'{"model":"gemini-4-neon-xhigh","stream":true}',
        ),
        # The login has one model, so the level sent beside it chooses no other.
        (
            "gemini-4-neon-high",
            [b'{"model":"gemini-4-neon","reasoning_effort":"low"}'],
            b'{"model":"gemini-4-neon-high","reasoning_effort":"low"}',
        ),
        # An issued name goes out byte for byte, also one spelled with an escape.
        (
            "gemini-4-neon-high",
            [rb'{"model": "gemini-4-neon\u002dhigh", "n": 1}'],
            rb'{"model": "gemini-4-neon\u002dhigh", "n": 1}',
        ),
        # An escaped short name, split over two network chunks.
        (
            "gemini-4-neon-high",
            [rb'{"a":{"model":"x"},"model":"gemini-4-n\u00', b'65on" ,"b":[1]}'],
            b'{"a":{"model":"x"},"model":"gemini-4-neon-high" ,"b":[1]}',
        ),
        # The model after a prompt larger than one replayed chunk.
        (
            "gemini-4-neon-high",
            [b'{"messages":"', b"p" * 3_000_000, b'","model":"gemini-4-neon"}'],
            b'{"messages":"' + b"p" * 3_000_000 + b'","model":"gemini-4-neon-high"}',
        ),
    ],
    ids=["neon", "helium", "xhigh", "other-level", "exact", "escaped", "after-prompt"],
)
async def test_a_seat_reaches_its_model_by_the_name_antigravity_sends(
    monkeypatch, issued, parts, forwarded
):
    """agy takes the level off the name; the proxy gets the name that was issued."""
    cred, _, session, token = _antigravity_seat(issued)
    request = await _relay_body(
        monkeypatch, cred, session, token, parts, "chat/completions"
    )
    assert request.content == forwarded
    # The body's length can change, so the caller's own must not be passed on.
    assert request.headers.get("content-length") in (None, str(len(forwarded)))


@pytest.mark.parametrize(
    "provider,issued,sent",
    [
        (CredentialProvider.ANTIGRAVITY, "gemini-4-neon-high", "gemini-4-neon-low"),
        (CredentialProvider.ANTIGRAVITY, "gemini-4-neon-high", "gemini-helium"),
        (CredentialProvider.ANTIGRAVITY, "gemini-4-neon-high", "gemini-4"),
        (CredentialProvider.ANTIGRAVITY, "gemini-4-neon-high", "gemini-4-neon-"),
        (CredentialProvider.ANTIGRAVITY, "gemini-4-neon", "gemini-4-neon-high"),
        # Only Antigravity's row lists one name per level; any other key stays exact.
        (CredentialProvider.OPENAI, "gemini-4-neon-high", "gemini-4-neon"),
        (CredentialProvider.OPENAI, "gpt-6-high", "gpt-6"),
    ],
)
async def test_a_short_name_opens_no_other_model(monkeypatch, provider, issued, sent):
    """Only the issued name without its level stands for it, and only on Antigravity."""
    cred, _, session, token = _antigravity_seat(issued, provider=provider)
    operation = (
        "responses" if provider is CredentialProvider.OPENAI else "chat/completions"
    )
    body = json.dumps({"model": sent, "reasoning_effort": "high"}).encode()
    with pytest.raises(HTTPException) as exc:
        await _relay_body(monkeypatch, cred, session, token, [body], operation)
    assert (exc.value.status_code, exc.value.detail) == (403, "Forbidden")


@pytest.mark.parametrize(
    "body,model",
    [
        (b'{"model":"gemini-4-neon","reasoning_effort":"low"}', "gemini-4-neon-low"),
        (b'{"reasoning_effort":"high","model":"gemini-4-neon"}', "gemini-4-neon-high"),
        (b'{"model":"gemini-4-neon-low"}', "gemini-4-neon-low"),
        (b'{"model":"gemini-3.8-flash","reasoning_effort":"low"}', "gemini-3.8-flash"),
        (b'{"model":"gemini-4-neon"}', None),
        (b'{"model":"gemini-4-neon","reasoning_effort":"medium"}', None),
        (b'{"model":"gemini-4-neon","reasoning_effort":null}', None),
        (b'{"model":"gemini-helium","reasoning_effort":"high"}', "gemini-helium-high"),
        (b'{"model":"gemini-helium"}', "gemini-helium-xhigh"),
    ],
)
async def test_the_level_picks_among_an_ordinary_runs_models(body, model):
    """An ordinary run on a private key may hold several levels; the call picks one."""
    models = (
        "antigravity/gemini-4-neon-low",
        "antigravity/gemini-4-neon-high",
        "antigravity/gemini-3.8-flash",
        "antigravity/gemini-3.8-flash-low",
        "antigravity/gemini-helium-high",
        "antigravity/gemini-helium-xhigh",
    )
    cred = _credential(provider=CredentialProvider.ANTIGRAVITY, tailnet_id=uuid4())
    use = api_proxy.ProxyUse("review", "code-review", models)
    token = api_proxy.proxy_key(cred, "client-secret", use)

    async def named() -> str:
        """The model the relay goes on with: it is checked again and sent."""
        async with cli_proxy._request_content(
            _request(headers=[], body=body), AsyncMock(), cred, "client-secret", token
        ) as (found, content):
            sent = json.loads(b"".join([chunk async for chunk in content]))
            assert sent["model"] == found
            return found

    if model is None:
        with pytest.raises(HTTPException) as exc:
            await named()
        assert exc.value.status_code == 403
    else:
        assert await named() == model


@pytest.mark.parametrize(
    "sent,change,check,reason",
    [
        # A key can stand where the model goes, so no sent name is shown, real or not.
        ("gemini-4-neon-low", None, "model in the body", "reason=other model"),
        ("claude-opus-4-6", None, "model in the body", "reason=other model"),
        ("sk-live-0123456789", None, "model in the body", "reason=other model"),
        ("gemini-sk-live-0123456789", None, "model in the body", "reason=other model"),
        ("gemini-4-neon-high", "stopped", "running job", None),
        ("gemini-4-neon-high", "token", "grant", "reason=InvalidSignatureError"),
    ],
    ids=[
        "sibling-model",
        "other-family",
        "key-as-model",
        "key-with-a-model-prefix",
        "stopped-job",
        "bad-token",
    ],
)
async def test_a_refusal_logs_its_check_and_no_key(
    monkeypatch, caplog, sent, change, check, reason
):
    """The caller gets the same plain 403; our log says which check gave it."""
    cred, job, session, token = _antigravity_seat("gemini-4-neon-high")
    if change == "stopped":
        job.status = RunStatus.SUCCEEDED
    if change == "token":
        token = token.rpartition(".")[0] + "." + "A" * 43
    # No level is set here, as the API's root logger drops what is under WARNING.
    body = json.dumps({"model": sent}).encode()
    with pytest.raises(HTTPException) as exc:
        await _relay_body(monkeypatch, cred, session, token, [body], "chat/completions")
    assert (exc.value.status_code, exc.value.detail) == (403, "Forbidden")
    (record,) = [r for r in caplog.records if r.name == cli_proxy.__name__]
    assert record.levelname == "INFO"
    line = record.getMessage()
    assert f"check={check} credential={cred.credential_id}" in line
    assert "operation=chat/completions" in line
    if change != "token":  # An unverified token's own claims are not repeated.
        assert f"subject={job.job_id} seat=agy issued=gemini-4-neon-high" in line
    assert reason is None or reason in line
    secrets = (*token.split("."), "client-secret", "sk-live")
    assert not any(part in line for part in secrets)
    assert sent == "gemini-4-neon-high" or sent not in line
