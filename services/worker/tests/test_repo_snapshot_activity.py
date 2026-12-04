"""A snapshot refresh for a source that is gone stops instead of retrying."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from ge_api.services.repo_sources import RepoSourceNotFound
from ge_worker import repo_imports
from ge_worker.repo_imports import RepoImportActivities


@asynccontextmanager
async def _sessions():
    """A sessionmaker whose one session commits nothing this test asserts."""
    session = SimpleNamespace(commit=AsyncMock())
    yield session


async def test_a_refresh_for_a_disconnected_source_returns_quietly(monkeypatch) -> None:
    """A deletion between the event and the read is nothing to refresh, not a retry."""

    @asynccontextmanager
    async def github_app():
        """The App the activity would open; no GitHub call happens."""
        yield object()

    monkeypatch.setattr(RepoImportActivities, "_github_app", lambda _self: github_app())
    monkeypatch.setattr(
        repo_imports,
        "load_repo_source_by_id",
        AsyncMock(side_effect=RepoSourceNotFound("gone")),
    )
    activities = RepoImportActivities(_sessions, object(), object())  # type: ignore[arg-type]

    await activities.snapshot(str(uuid4()))
