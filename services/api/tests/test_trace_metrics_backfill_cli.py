"""The trace-metrics backfill reports each trial and keeps going past a failure."""

import argparse
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import uuid4

from ge_api import cli


async def test_a_failed_save_rolls_back_and_the_backfill_continues(monkeypatch, capsys):
    """One trial's failure is rolled back and counted; the next trial still saves."""
    ids = [uuid4(), uuid4()]
    sessions: list[AsyncMock] = []

    @asynccontextmanager
    async def scope():
        """A fresh mocked session per trial, as session_scope opens one."""
        session = AsyncMock()
        sessions.append(session)
        yield session

    save = AsyncMock(side_effect=[RuntimeError("storage down"), {"state": "available"}])
    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "trials_missing_metrics", AsyncMock(return_value=ids))
    monkeypatch.setattr(cli, "save_trial_metrics", save)
    monkeypatch.setattr(cli, "build_object_storage", lambda settings: object())
    monkeypatch.setattr(cli, "lane_output_storage_for", lambda settings, storage: None)
    args = argparse.Namespace(limit=None, concurrency=1, dry_run=False)

    assert await cli._run_trace_metrics_backfill(args) == 1
    assert save.await_count == 2
    # sessions[0] listed the trials; the failed save's own session rolled back.
    sessions[1].rollback.assert_awaited_once()
    sessions[2].rollback.assert_not_awaited()
    out = capsys.readouterr()
    assert "available            1" in out.out and "failed               1" in out.out
    assert str(ids[0]) in out.err
