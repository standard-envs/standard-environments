"""The default-branch read stores the snapshot; an explicit ref stores nothing."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ge_api.services import repo_sources
from ge_api.services.repo_sources import (
    Headline,
    ManifestReport,
    headline_of,
)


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
async def test_a_superseded_read_keeps_the_newer_snapshot(monkeypatch) -> None:
    """A conditional write that lost the marker race publishes nothing."""
    source, session = _source(), _session(rowcount=0)
    newer = datetime(2026, 12, 4, 12, 5, tzinfo=UTC)
    newer_snapshot = {"status": "found", "commit": "newer", "sets": []}
    source.snapshot = newer_snapshot

    async def read(*_args, **_kwargs):
        """Mark the row stale, as a webhook committing mid-read would."""
        source.snapshot_stale_at = newer
        return _reports()

    monkeypatch.setattr(repo_sources, "authorize_source", AsyncMock(return_value="t"))
    monkeypatch.setattr(repo_sources, "eval_sets", read)

    await repo_sources.read_sets(session, source, object())

    assert source.snapshot is newer_snapshot
    assert source.snapshot_stale_at == newer
    session.execute.assert_awaited_once()
    session.flush.assert_awaited_once()


def test_one_rule_decides_the_headline_and_the_reason() -> None:
    """One set keeps its reason; several keep the first found set's or the first's."""
    missing = ManifestReport("missing", "abc", reason="no se.toml", path="a/se.toml")
    found = ManifestReport("found", "abc", path="b/se.toml")
    invalid = ManifestReport("invalid", "abc", reason="bad toml", path="c/se.toml")

    assert headline_of([missing]) == Headline(missing, "no se.toml")
    assert headline_of([missing, found]) == Headline(found, None)
    assert headline_of([missing, invalid]) == Headline(missing, "no se.toml")
