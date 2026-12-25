"""What the private proxy key of a start.sh run opens, and what ends it."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from ge_api.db.tables import JobSubmission
from ge_api.deps import get_services, get_session
from ge_api.routers import cli_proxy
from ge_api.services.api_proxy import ProxyUse, proxy_key
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.runner import RunStatus

SECRET = "made-up-client-key"
LIST = b'{"object":"list","data":[{"id":"gpt-6-luna"}]}'
GEMINI = "v1beta/models/{}:streamGenerateContent?alt=sse"


def _login(**changes: Any) -> SimpleNamespace:
    """A saved private proxy whose list was read for one family alone."""
    row = SimpleNamespace(
        credential_id=uuid4(),
        user_id="owner",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_PROXY,
        secret_ref="vault/proxy",
        proxy_url="https://peer.example.ts.net",
        tailnet_id=uuid4(),
        revoked_at=None,
        proxy_models=["gpt-6-luna"],
    )
    vars(row).update(changes)
    return row


def _job(**changes: Any) -> SimpleNamespace:
    """A running launch from a package's own start.sh."""
    job = SimpleNamespace(
        job_id=uuid4(),
        status=RunStatus.RUNNING,
        cancel_requested_at=None,
        workflow_run_id="run-1",
        harbor_job_config={
            "agents": [{"name": "team-harness"}],
            "start_sh": {"args": []},
        },
    )
    vars(job).update(changes)
    return job


@pytest.fixture
def reached(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """Every request the proxy itself was sent, over a stand-in private network."""
    seen: list[httpx.Request] = []

    async def upstream(request: httpx.Request) -> httpx.Response:
        """Keep the request, read to its end, and answer as the proxy does."""
        await request.aread()
        seen.append(request)
        listed = request.method == "GET"
        return httpx.Response(
            200, stream=httpx.ByteStream(LIST if listed else b"data: {}\n\n")
        )

    @asynccontextmanager
    async def peer(*_: object) -> AsyncIterator[httpx.MockTransport]:
        """Stand in for the connection to the owner's network."""
        yield httpx.MockTransport(upstream)

    monkeypatch.setattr(cli_proxy, "peer_transport", peer)
    monkeypatch.setattr(
        cli_proxy, "tailnet_key", AsyncMock(return_value=SimpleNamespace(secret="ts"))
    )
    return seen


async def _send(
    login: SimpleNamespace,
    job: SimpleNamespace,
    key: str,
    path: str,
    body: object = None,
    *,
    header: str = "authorization",
    method: str = "POST",
) -> httpx.Response:
    """One call from the run's machine through the real routes."""
    session = AsyncMock()
    session.scalar.return_value = login
    session.get.side_effect = lambda table, key, **_: (
        job if table is JobSubmission and key == job.job_id else None
    )
    services = MagicMock()
    services.secrets.get = AsyncMock(return_value=SECRET)
    app = FastAPI()
    app.include_router(cli_proxy.router)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_services] = lambda: services
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://app.test"
    ) as client:
        return await client.request(
            method,
            f"/cli-proxy/{login.credential_id}/{path}",
            headers={header: f"Bearer {key}" if header == "authorization" else key},
            content=body if isinstance(body, bytes) else json.dumps(body).encode(),
        )


def _key(
    login: SimpleNamespace,
    job: SimpleNamespace,
    kind: str = "start_sh",
    models: tuple[str, ...] = (),
) -> str:
    """The key the worker signs for *job* on *login*."""
    use = ProxyUse(kind, str(job.job_id), models, job.workflow_run_id)
    return proxy_key(login, SECRET, use)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("path", "model", "sent_in", "key_in"),
    [
        ("v1/messages", "deepseek-flash", "x-api-key", "x-api-key"),
        ("v1/messages/count_tokens", "deepseek-flash", "x-api-key", "x-api-key"),
        ("v1/responses", "gpt-6.1-terra", "authorization", "authorization"),
        (
            GEMINI.format("gemini-4-hydrogen-high"),
            "gemini-4-hydrogen-high",
            "x-goog-api-key",
            "x-goog-api-key",
        ),
        ("v1/chat/completions", "grok-4.7", "authorization", "authorization"),
        ("v1/responses", "grok-4.7", "authorization", "authorization"),
        ("v1/chat/completions", "deepseek-flash", "authorization", "authorization"),
        ("v1/messages", "claude-sonnet-5-5", "x-api-key", "x-api-key"),
        ("v1/chat/completions", "vendor/model-7b", "authorization", "authorization"),
    ],
    ids=[
        "claude",
        "claude-count",
        "codex",
        "agy",
        "grok-chat",
        "grok-responses",
        "pi",
        "claude-judge",
        "a-name-with-its-vendor",
    ],
)
@pytest.mark.parametrize("saved", [["gpt-6-luna"], None], ids=["one-family", "no-list"])
async def test_every_client_of_a_team_reaches_its_model_on_one_login(
    reached: list[httpx.Request],
    path: str,
    model: str,
    sent_in: str,
    key_in: str,
    saved: list[str] | None,
) -> None:
    """The launcher picks each seat's model, so the saved list closes none of them. The
    proxy gets the call as sent, with its own key in place of the run's."""
    login, job = _login(proxy_models=saved), _job()
    body = {"stream": True} if path.startswith("v1beta") else {"model": model, "n": 1}

    answer = await _send(login, job, _key(login, job), path, body, header=sent_in)

    assert (answer.status_code, answer.content) == (200, b"data: {}\n\n")
    (call,) = reached
    assert (call.method, str(call.url)) == ("POST", f"{login.proxy_url}/{path}")
    assert json.loads(call.content) == body
    assert call.headers[key_in].removeprefix("Bearer ") == SECRET


async def test_a_start_sh_run_can_list_the_models(reached: list[httpx.Request]) -> None:
    """A CLI may ask for the list when it starts, as one did on 2026-12-24."""
    login, job = _login(), _job()
    path = "v1/models?client_version=1.2.3"

    answer = await _send(login, job, _key(login, job), path, method="GET")

    assert (answer.status_code, answer.content) == (200, LIST)
    (call,) = reached
    assert (call.method, str(call.url)) == ("GET", f"{login.proxy_url}/{path}")
    assert call.headers["authorization"] == f"Bearer {SECRET}"


@pytest.mark.parametrize(
    "path", ["v1/responses", GEMINI.format("gpt-6-luna"), "v1/models"]
)
@pytest.mark.parametrize(
    "change",
    [
        {"cancel_requested_at": datetime.now(UTC)},
        {"status": RunStatus.SUCCEEDED},
        {"status": RunStatus.PENDING},
        {"workflow_run_id": "run-2"},
        {"harbor_job_config": {"agents": [{"name": "codex"}]}},
    ],
    ids=["stopped", "finished", "pending", "another-run", "ordinary-job"],
)
async def test_the_key_ends_with_its_run(
    reached: list[httpx.Request], path: str, change: dict[str, Any]
) -> None:
    """It works for a start.sh job that is running, and for nothing else."""
    login, job = _login(), _job()
    key = _key(login, job)
    vars(job).update(change)
    method = "GET" if path == "v1/models" else "POST"
    answer = await _send(login, job, key, path, {"model": "gpt-6-luna"}, method=method)
    assert answer.status_code == 403
    assert not reached


async def test_the_key_opens_no_other_login(reached: list[httpx.Request]) -> None:
    """A second proxy of the same person, kept under the same client key, stays shut."""
    login, job = _login(), _job()
    body = {"model": "gpt-6-luna"}
    answer = await _send(_login(), job, _key(login, job), "v1/responses", body)
    assert answer.status_code == 403
    assert not reached


@pytest.mark.parametrize(
    "body",
    [
        b'{"input":"x"}',
        b'{"model":"gpt-6-luna","model":"grok-4.7"}',
        b'{"model":"gpt-6-luna","Model":"grok-4.7"}',
        b'{"model":["gpt-6-luna"]}',
        b'{"model":""}',
        b'{"model":"../v1/files"}',
        b'{"model":"vendor//model"}',
        b'{"model":"two words"}',
        b'{"model":"' + b"m" * 7000 + b'"}',
        b'{"model":"gpt-6-luna"} {}',
    ],
    ids=[
        "none",
        "twice",
        "two-spellings",
        "a-list",
        "empty",
        "a-path",
        "an-empty-part",
        "a-space",
        "too-long",
        "two-objects",
    ],
)
async def test_the_body_still_names_one_plain_model(
    reached: list[httpx.Request], body: bytes
) -> None:
    """Any model is not any body: the relay must know which one it passes on."""
    login, job = _login(), _job()
    answer = await _send(login, job, _key(login, job), "v1/responses", body)
    assert answer.status_code == 403
    assert not reached


@pytest.mark.parametrize(
    ("path", "body", "status"),
    [
        ("v1/chat/completions", {"model": "gemini-4-neon-high"}, 200),
        ("v1/chat/completions", {"model": "gemini-helium-high"}, 403),
        (GEMINI.format("gemini-4-neon-high"), {"contents": []}, 200),
        (GEMINI.format("gemini-helium-high"), {"contents": []}, 403),
        (GEMINI.format("gemini-4-neon-high"), {"model": "gemini-helium-high"}, 403),
    ],
    ids=["chat-own", "chat-other", "gemini-own", "gemini-other", "gemini-two-names"],
)
@pytest.mark.parametrize(
    "models", [("antigravity/gemini-4-neon-high",), ()], ids=["picked", "saved-list"]
)
async def test_an_ordinary_run_reaches_its_own_models_on_either_path(
    reached: list[httpx.Request],
    models: tuple[str, ...],
    path: str,
    body: dict[str, Any],
    status: int,
) -> None:
    """A run's key names its models, or leaves them to the saved list, as before.
    Google's own path takes the same key for the same models as the other paths."""
    login = _login(
        provider=CredentialProvider.ANTIGRAVITY, proxy_models=["gemini-4-neon-high"]
    )
    job = _job(harbor_job_config={"agents": [{"name": "antigravity-cli"}]})
    answer = await _send(login, job, _key(login, job, "job", models), path, body)
    assert answer.status_code == status
    assert [str(call.url) for call in reached] == (
        [f"{login.proxy_url}/{path}"] if status == 200 else []
    )


async def test_another_model_in_the_url_is_refused_before_the_prompt_is_read(
    reached: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Google's path names the model first, so a long prompt is not kept for nothing."""
    spool = MagicMock(side_effect=AssertionError("the prompt was read"))
    monkeypatch.setattr(cli_proxy.anyio, "TemporaryFile", spool)
    login, job = _login(), _job()
    key, path = _key(login, job, "job"), GEMINI.format("gemini-helium-high")
    answer = await _send(login, job, key, path, {"contents": []})
    assert answer.status_code == 403
    assert not reached


@pytest.mark.parametrize("holder", ["ordinary-run", "team-seat"])
async def test_only_a_start_sh_run_lists_the_models(
    reached: list[httpx.Request], holder: str
) -> None:
    """The proxy's list names models that no other key opens."""
    login, job = _login(), _job()
    key = _key(login, job, "job", ("gpt-6-luna",))
    if holder == "team-seat":
        seat = {
            "provider": "openai",
            "kind": "api_proxy",
            "route": "proxy",
            "protocol": "responses",
            "harness": "codex",
            "model": "gpt-6-luna",
        }
        key = proxy_key(login, SECRET, ProxyUse.team_seat(job, "lead", seat))  # type: ignore[arg-type]
    answer = await _send(login, job, key, "v1/models", method="GET")
    assert answer.status_code == 403
    assert not reached
