"""The repo-sources webhook verifies the signature before it reads or marks rows."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, call
from uuid import uuid4

import pytest
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient, Response
from pydantic import SecretStr

from ge_api.deps import get_api_config, get_repo_snapshot_starter, get_session
from ge_api.routers import github_repo_webhook
from ge_api.services.repo_sources import mark_snapshot_stale, snapshot_event_ids


def test_the_webhook_is_registered_on_the_production_app() -> None:
    """A route mounted only in tests answers 404 in production."""
    from ge_api.main import create_app

    app = create_app()

    assert app.url_path_for("repo_source_webhook") == "/repo-sources/github/webhook"


def _signature(secret: str, body: bytes) -> str:
    """GitHub's `sha256=<hex>` HMAC header."""
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _app(secret: str | None, start, session=None) -> FastAPI:
    """The webhook route with fake dependencies."""
    app = FastAPI()
    app.include_router(github_repo_webhook.router)
    session = session or SimpleNamespace(commit=AsyncMock())
    app.dependency_overrides[get_api_config] = lambda: SimpleNamespace(
        repo_sources_webhook_secret=SecretStr(secret) if secret else None
    )
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_repo_snapshot_starter] = lambda: start
    return app


def _client(
    secret: str | None,
    mark,
    start,
    *,
    raise_app_exceptions: bool = True,
    session=None,
) -> AsyncClient:
    """A FastAPI client whose route dependencies are fakes."""
    app = _app(secret, start, session)
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=raise_app_exceptions),
        base_url="http://test",
    )


def _listening_client(listener, start, session=None) -> TestClient:
    """A client over an app where an added router's lifespan yields the listener."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[dict[str, object]]:
        """Yield the listener as lifespan state, which lands on `request.state`."""
        yield {"github_delivery_listener": listener}

    app = _app("secret", start, session)
    app.include_router(APIRouter(lifespan=lifespan))
    return TestClient(app, raise_server_exceptions=False)


def _deliver(
    client: TestClient,
    event: str,
    payload: dict,
    *,
    delivery_id: str | None = None,
    secret: str = "secret",
) -> Response:
    """Post one delivery signed with *secret*, as the relay forwards it."""
    body = json.dumps(payload).encode()
    headers = {
        "x-hub-signature-256": _signature(secret, body),
        "x-github-event": event,
    }
    if delivery_id is not None:
        headers["x-github-delivery"] = delivery_id
    return client.post("/repo-sources/github/webhook", content=body, headers=headers)


@pytest.mark.anyio
async def test_unset_secret_answers_404(monkeypatch) -> None:
    """Without the App's secret the route does not exist."""
    mark, start = AsyncMock(), AsyncMock()
    monkeypatch.setattr(github_repo_webhook, "mark_snapshot_stale", mark)
    async with _client(None, mark, start) as client:
        response = await client.post("/repo-sources/github/webhook", content=b"{}")
    assert response.status_code == 404
    mark.assert_not_awaited()
    start.assert_not_awaited()


@pytest.mark.anyio
async def test_bad_signature_is_refused_before_any_read(monkeypatch) -> None:
    """A wrong signature is 401 and the row marker is never called."""
    mark, start = AsyncMock(), AsyncMock()
    monkeypatch.setattr(github_repo_webhook, "mark_snapshot_stale", mark)
    body = (
        b'{"repository": {"id": 7, "default_branch": "main"}, "ref": "refs/heads/main"}'
    )
    async with _client("secret", mark, start) as client:
        response = await client.post(
            "/repo-sources/github/webhook",
            content=body,
            headers={"x-hub-signature-256": "sha256=00", "x-github-event": "push"},
        )
    assert response.status_code == 401
    mark.assert_not_awaited()
    start.assert_not_awaited()


@pytest.mark.anyio
async def test_verified_push_marks_and_starts_the_refresh(monkeypatch) -> None:
    """A signed default-branch push commits its marks before starting a refresh."""
    order: list[str] = []
    session = SimpleNamespace(
        commit=AsyncMock(side_effect=lambda: order.append("commit"))
    )
    mark, start = AsyncMock(), AsyncMock()
    start.side_effect = lambda _source_id: order.append("start")
    monkeypatch.setattr(github_repo_webhook, "mark_snapshot_stale", mark)
    source_id = uuid4()
    mark.return_value = [source_id]
    body = json.dumps(
        {
            "repository": {"id": 7, "default_branch": "main"},
            "ref": "refs/heads/main",
        }
    ).encode()
    async with _client("secret", mark, start, session=session) as client:
        response = await client.post(
            "/repo-sources/github/webhook",
            content=body,
            headers={
                "x-hub-signature-256": _signature("secret", body),
                "x-github-event": "push",
            },
        )
    assert response.status_code == 202
    mark.assert_awaited_once()
    start.assert_awaited_once_with(source_id)
    assert order == ["commit", "start"]


class _Scalars:
    """The UPDATE ... RETURNING rows a fake session reads."""

    def __init__(self, source_ids: list) -> None:
        """Return these ids."""
        self.source_ids = source_ids

    def all(self) -> list:
        """The returned source ids."""
        return self.source_ids


class _MarkSession:
    """A session that records the stale-mark statement without a database."""

    def __init__(self, source_ids: list) -> None:
        """Answer with these source ids."""
        self.source_ids = source_ids
        self.statement = None

    async def scalars(self, statement):  # noqa: ANN001, ANN201
        """Record the update and answer its RETURNING rows."""
        self.statement = statement
        return _Scalars(self.source_ids)


@pytest.mark.anyio
async def test_mark_marks_matching_rows_and_returns_their_ids() -> None:
    """A push filters on the repository id; installation events on its installation."""
    source_ids = [uuid4(), uuid4()]
    push = _MarkSession(source_ids)
    push_payload = {
        "repository": {"id": 7, "default_branch": "main"},
        "ref": "refs/heads/main",
    }

    assert await mark_snapshot_stale(push, "push", push_payload) == source_ids
    assert "github_repo_id IN" in str(push.statement)
    assert "installation_id IN" not in str(push.statement)

    installation = _MarkSession(source_ids)
    assert (
        await mark_snapshot_stale(
            installation, "installation", {"installation": {"id": 99}}
        )
        == source_ids
    )
    assert "installation_id IN" in str(installation.statement)
    assert "github_repo_id IN" not in str(installation.statement)


def test_event_ids_cover_push_repository_and_installation() -> None:
    """Only the events that move a default branch or its repository mark rows."""
    push = {"repository": {"id": 7, "default_branch": "main"}, "ref": "refs/heads/main"}
    assert snapshot_event_ids("push", push) == ([7], [])
    assert snapshot_event_ids("push", {**push, "ref": "refs/heads/other"}) == ([], [])
    for action in ("edited", "renamed", "transferred", "privatized", "deleted"):
        assert snapshot_event_ids(
            "repository", {"action": action, "repository": {"id": 7}}
        ) == ([7], [])
    assert snapshot_event_ids(
        "repository", {"action": "opened", "repository": {"id": 7}}
    ) == ([], [])
    installation = {"installation": {"id": 99}}
    assert snapshot_event_ids("installation", installation) == ([], [99])
    changed = {
        "installation": {"id": 99},
        "repositories_added": [{"id": 7}],
        "repositories_removed": [{"id": 8}],
    }
    assert snapshot_event_ids("installation_repositories", changed) == ([7, 8], [])
    assert snapshot_event_ids("installation_repositories", installation) == ([], [])
    assert snapshot_event_ids("issues", {}) == ([], [])


@pytest.mark.anyio
async def test_a_body_over_the_webhook_limit_is_refused_while_streaming(
    monkeypatch,
) -> None:
    """The public route bounds a chunked body even without a truthful Content-Length."""
    monkeypatch.setattr(github_repo_webhook, "MAX_WEBHOOK_BYTES", 4)

    class Request:
        """A request whose declared length lies and whose stream is too long."""

        headers = {"content-length": "1"}

        async def stream(self):  # noqa: ANN202
            """More bytes than the configured bound."""
            yield b"12345"

    with pytest.raises(HTTPException) as refused:
        await github_repo_webhook._bounded_body(Request())  # noqa: SLF001

    assert refused.value.status_code == 413


@pytest.mark.anyio
async def test_a_failed_start_still_tries_every_source(monkeypatch) -> None:
    """Temporal failing on one source must not strand the event's other sources."""
    mark, start = AsyncMock(), AsyncMock()
    monkeypatch.setattr(github_repo_webhook, "mark_snapshot_stale", mark)
    source_ids = [uuid4(), uuid4(), uuid4()]
    mark.return_value = source_ids
    start.side_effect = [RuntimeError("down"), None, RuntimeError("again")]
    body = json.dumps(
        {
            "repository": {"id": 7, "default_branch": "main"},
            "ref": "refs/heads/main",
        }
    ).encode()
    async with _client("secret", mark, start, raise_app_exceptions=False) as client:
        response = await client.post(
            "/repo-sources/github/webhook",
            content=body,
            headers={
                "x-hub-signature-256": _signature("secret", body),
                "x-github-event": "push",
            },
        )
    assert response.status_code == 500
    assert [call.args[0] for call in start.await_args_list] == source_ids


@pytest.mark.anyio
async def test_empty_secret_answers_404(monkeypatch) -> None:
    """An empty environment value is unconfigured, not an empty signing key."""
    mark, start = AsyncMock(), AsyncMock()
    monkeypatch.setattr(github_repo_webhook, "mark_snapshot_stale", mark)
    async with _client("", mark, start) as client:
        response = await client.post("/repo-sources/github/webhook", content=b"{}")
    assert response.status_code == 404
    mark.assert_not_awaited()


def test_a_listener_hears_every_signed_delivery_after_the_commit() -> None:
    """An event the snapshots ignore still arrives; a missing delivery id is empty."""
    order: list[str] = []
    session = SimpleNamespace(
        commit=AsyncMock(side_effect=lambda: order.append("commit"))
    )
    listener = AsyncMock(side_effect=lambda *_: order.append("listener"))
    payload = {"action": "labeled", "repository": {"id": 7}}
    with _listening_client(listener, AsyncMock(), session) as client:
        forged = _deliver(client, "issues", payload, secret="wrong")
        named = _deliver(client, "issues", payload, delivery_id="72d3162e")
        unnamed = _deliver(client, "issues", payload)
    assert [r.status_code for r in (forged, named, unnamed)] == [401, 202, 202]
    assert listener.await_args_list == [
        call("issues", "72d3162e", payload),
        call("issues", "", payload),
    ]
    assert order == ["commit", "listener", "commit", "listener"]


@pytest.mark.parametrize("failing", ["listener", "refresh"])
def test_a_listener_and_the_refreshes_do_not_stop_each_other(
    monkeypatch, failing: str
) -> None:
    """Whichever fails, the other still runs and GitHub gets a 500."""
    source_ids = [uuid4(), uuid4()]
    monkeypatch.setattr(
        github_repo_webhook,
        "mark_snapshot_stale",
        AsyncMock(return_value=source_ids),
    )
    listener, start = AsyncMock(), AsyncMock()
    {"listener": listener, "refresh": start}[failing].side_effect = RuntimeError("down")
    with _listening_client(listener, start) as client:
        response = _deliver(client, "push", {}, delivery_id="72d3162e")
    assert response.status_code == 500
    assert [c.args[0] for c in start.await_args_list] == source_ids
    listener.assert_awaited_once_with("push", "72d3162e", {})
