"""The default-branch read stores the snapshot; an explicit ref stores nothing."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ge_api.services import repo_sources
from ge_api.services.repo_sources import ManifestReport


def _source() -> SimpleNamespace:
    """A connected source with an empty snapshot and an event-marked stale time."""
    return SimpleNamespace(
        source_id="source-1",
        default_branch="main",
        manifest_path="se.toml",
        snapshot=None,
        snapshot_stale_at=datetime(2026, 12, 4, 12, 0, tzinfo=UTC),
    )


def _reports() -> list[ManifestReport]:
    """One found eval set at a commit."""
    return [ManifestReport("found", "abc123", path="evals/one/se.toml")]


def _session(rowcount: int = 1) -> SimpleNamespace:
    """A session whose conditional update reports *rowcount* without a database."""
    return SimpleNamespace(
        flush=AsyncMock(),
        execute=AsyncMock(return_value=SimpleNamespace(rowcount=rowcount)),
    )


@pytest.mark.anyio
async def test_default_branch_read_stores_the_snapshot(monkeypatch) -> None:
    """The default branch's sets land on the row and the event marker clears."""
    source, session = _source(), _session()
    monkeypatch.setattr(repo_sources, "authorize_source", AsyncMock(return_value="t"))
    monkeypatch.setattr(repo_sources, "eval_sets", AsyncMock(return_value=_reports()))

    await repo_sources.read_sets(session, source, object())

    assert source.snapshot == {
        "status": "found",
        "commit": "abc123",
        "reason": None,
        "sets": [
            {
                "path": "evals/one/se.toml",
                "status": "found",
                "reason": None,
                "manifest": None,
            }
        ],
    }
    assert source.snapshot_stale_at is None
    session.execute.assert_awaited()
    session.flush.assert_awaited_once()


@pytest.mark.anyio
async def test_explicit_ref_read_stores_nothing(monkeypatch) -> None:
    """A historical read leaves the default-branch snapshot and marker alone."""
    source, session = _source(), _session()
    monkeypatch.setattr(repo_sources, "authorize_source", AsyncMock(return_value="t"))
    monkeypatch.setattr(repo_sources, "eval_sets", AsyncMock(return_value=_reports()))

    await repo_sources.read_sets(session, source, object(), ref="release")

    assert source.snapshot is None
    assert source.snapshot_stale_at == datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    session.flush.assert_not_awaited()


@pytest.mark.anyio
async def test_event_during_the_read_keeps_the_snapshot_stale(monkeypatch) -> None:
    """A webhook that marks the row while GitHub is being read is not cleared."""
    source, session = _source(), _session(rowcount=0)
    newer = datetime(2026, 12, 4, 12, 5, tzinfo=UTC)

    async def read(*_args, **_kwargs):
        """Mark the row stale, as a webhook committing mid-read would."""
        source.snapshot_stale_at = newer
        return _reports()

    monkeypatch.setattr(repo_sources, "authorize_source", AsyncMock(return_value="t"))
    monkeypatch.setattr(repo_sources, "eval_sets", read)

    await repo_sources.read_sets(session, source, object())

    assert source.snapshot is not None
    assert source.snapshot_stale_at == newer
