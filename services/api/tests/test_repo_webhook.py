"""The repo-sources webhook verifies the signature before it reads or marks rows."""

from __future__ import annotations

import hashlib
import hmac
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from ge_api.deps import get_api_config, get_repo_snapshot_starter, get_session
from ge_api.routers import github_repo_webhook
from ge_api.services.repo_sources import snapshot_event_ids


def _signature(secret: str, body: bytes) -> str:
    """GitHub's `sha256=<hex>` HMAC header."""
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _client(
    secret: str | None,
    mark,
    start,
    *,
    raise_app_exceptions: bool = True,
    session=None,
) -> AsyncClient:
    """A FastAPI client whose route dependencies are fakes."""
    app = FastAPI()
    app.include_router(github_repo_webhook.router)
    session = session or SimpleNamespace(commit=AsyncMock())
    app.dependency_overrides[get_api_config] = lambda: SimpleNamespace(
        repo_sources_webhook_secret=SecretStr(secret) if secret else None
    )
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_repo_snapshot_starter] = lambda: start
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=raise_app_exceptions),
        base_url="http://test",
    )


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


def test_event_ids_cover_push_repository_and_installation() -> None:
    """Only the events that move a default branch or its repository mark rows."""
    push = {"repository": {"id": 7, "default_branch": "main"}, "ref": "refs/heads/main"}
    assert snapshot_event_ids("push", push) == ([7], [])
    assert snapshot_event_ids("push", {**push, "ref": "refs/heads/other"}) == ([], [])
    repository = {"action": "edited", "repository": {"id": 7}}
    assert snapshot_event_ids("repository", repository) == ([7], [])
    assert snapshot_event_ids(
        "repository", {"action": "opened", "repository": {"id": 7}}
    ) == ([], [])
    installation = {"installation": {"id": 99}}
    assert snapshot_event_ids("installation", installation) == ([], [99])
    assert snapshot_event_ids("installation_repositories", installation) == ([], [99])
    assert snapshot_event_ids("issues", {}) == ([], [])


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
