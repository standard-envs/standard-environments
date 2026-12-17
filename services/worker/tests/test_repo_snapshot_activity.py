"""A snapshot refresh reads and commits a source, and stops when it is gone."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from ge_api.services.repo_sources import RepoSourceNotFound
from ge_worker import repo_imports
from ge_worker.repo_imports import RepoImportActivities


@asynccontextmanager
async def _github_app():
    """The App the activity would open; no GitHub call happens."""
    yield object()


def test_the_import_activities_register_the_snapshot_refresh() -> None:
    """The worker serves the activity name the workflow asks for."""
    activities = RepoImportActivities(lambda: None, object(), None)  # type: ignore[arg-type]

    names = [fn.__temporal_activity_definition.name for fn in activities.all()]

    assert "repo_snapshot_refresh" in names


async def test_a_configured_refresh_reads_and_commits_the_source(monkeypatch) -> None:
    """The activity loads the source, stores its sets and commits."""
    source = SimpleNamespace(source_id="source-1")
    order: list[str] = []
    session = SimpleNamespace(
        commit=AsyncMock(side_effect=lambda: order.append("commit"))
    )

    @asynccontextmanager
    async def sessions():
        """The activity's one session."""
        yield session

    load = AsyncMock(side_effect=lambda *_: order.append("load") or source)
    read = AsyncMock(side_effect=lambda *_, **__: order.append("read"))
    legacy = AsyncMock(side_effect=lambda *_, **__: order.append("legacy"))
    monkeypatch.setattr(
        RepoImportActivities, "_github_app", lambda _self: _github_app()
    )
    monkeypatch.setattr(repo_imports, "load_repo_source_by_id", load)
    monkeypatch.setattr(repo_imports, "read_sets", read)
    monkeypatch.setattr(repo_imports, "resolve_legacy", legacy)
    activities = RepoImportActivities(sessions, object(), object())  # type: ignore[arg-type]

    await activities.snapshot(str(uuid4()))

    load.assert_awaited_once()
    read.assert_awaited_once()
    legacy.assert_awaited_once()
    assert order == ["load", "commit", "read", "legacy", "commit"]


async def test_a_refresh_for_a_disconnected_source_returns_quietly(monkeypatch) -> None:
    """A deletion between the event and the read is nothing to refresh, not a retry."""
    session = SimpleNamespace(commit=AsyncMock())

    @asynccontextmanager
    async def sessions():
        """The activity's one session."""
        yield session

    monkeypatch.setattr(
        RepoImportActivities, "_github_app", lambda _self: _github_app()
    )
    monkeypatch.setattr(
        repo_imports,
        "load_repo_source_by_id",
        AsyncMock(side_effect=RepoSourceNotFound("gone")),
    )
    activities = RepoImportActivities(sessions, object(), object())  # type: ignore[arg-type]

    await activities.snapshot(str(uuid4()))

    session.commit.assert_not_awaited()


async def test_a_refresh_disconnected_during_read_skips_legacy(monkeypatch) -> None:
    """A source deleted during GitHub authorization has nothing left to resolve."""
    session = SimpleNamespace(commit=AsyncMock())

    @asynccontextmanager
    async def sessions():
        """The refresh's session."""
        yield session

    monkeypatch.setattr(
        RepoImportActivities, "_github_app", lambda _self: _github_app()
    )
    monkeypatch.setattr(
        repo_imports, "load_repo_source_by_id", AsyncMock(return_value=object())
    )
    monkeypatch.setattr(
        repo_imports, "read_sets", AsyncMock(side_effect=RepoSourceNotFound("gone"))
    )
    legacy = AsyncMock()
    monkeypatch.setattr(repo_imports, "resolve_legacy", legacy)
    activities = RepoImportActivities(sessions, object(), object())  # type: ignore[arg-type]

    await activities.snapshot(str(uuid4()))

    legacy.assert_not_awaited()
    session.commit.assert_awaited_once()
