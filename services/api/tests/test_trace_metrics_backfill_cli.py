"""The trace-metrics backfill reports each trial and keeps going past a failure."""

import argparse
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import uuid4

import sqlalchemy as sa

from ge_api import cli
from ge_api.services import trace_metrics_refresh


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


async def test_the_records_backfill_copies_a_saved_groups_missing_trials(
    monkeypatch, capsys
):
    """A saved group chooses the trials, and a failed copy is counted, not fatal."""
    ids = [uuid4(), uuid4()]
    task_ids = [uuid4()]
    group = uuid4()

    @asynccontextmanager
    async def scope():
        """A mocked session per trial, as session_scope opens one."""
        yield AsyncMock()

    tasks = AsyncMock(return_value=task_ids)
    missing = AsyncMock(return_value=ids)
    save = AsyncMock(side_effect=[RuntimeError("storage down"), {"state": "available"}])
    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "saved_group_tasks", tasks)
    monkeypatch.setattr(cli, "trials_missing_records", missing)
    monkeypatch.setattr(cli, "save_trial_records", save)
    monkeypatch.setattr(cli, "build_object_storage", lambda settings: object())
    monkeypatch.setattr(cli, "lane_output_storage_for", lambda settings, storage: None)
    args = argparse.Namespace(
        saved_group=[group], limit=None, concurrency=1, dry_run=False
    )

    assert await cli._run_trial_records_backfill(args) == 1

    assert tasks.await_args.args[1] == [group]
    assert missing.await_args.kwargs == {"task_ids": task_ids, "limit": None}
    assert save.await_count == 2
    out = capsys.readouterr()
    assert "available            1" in out.out and "failed               1" in out.out


async def test_the_records_backfill_dry_run_copies_nothing(monkeypatch, capsys):
    """A dry run reports the count and opens no storage."""

    @asynccontextmanager
    async def scope():
        """A mocked session."""
        yield AsyncMock()

    save = AsyncMock()
    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(
        cli, "trials_missing_records", AsyncMock(return_value=[uuid4()])
    )
    monkeypatch.setattr(cli, "save_trial_records", save)
    args = argparse.Namespace(saved_group=None, limit=5, concurrency=2, dry_run=True)

    assert await cli._run_trial_records_backfill(args) == 0

    save.assert_not_awaited()
    assert "missing              1" in capsys.readouterr().out


async def test_the_records_backfill_hands_every_save_the_store_it_built(monkeypatch):
    """Each trial's save receives, as `secrets`, the one store the command built."""
    store = object()
    save = AsyncMock(return_value={"state": "available"})

    @asynccontextmanager
    async def scope():
        """A mocked session per trial."""
        yield AsyncMock()

    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(
        cli, "trials_missing_records", AsyncMock(return_value=[uuid4(), uuid4()])
    )
    monkeypatch.setattr(cli, "save_trial_records", save)
    monkeypatch.setattr(cli, "build_secret_store", lambda settings: store)
    monkeypatch.setattr(cli, "build_object_storage", lambda settings: object())
    monkeypatch.setattr(cli, "lane_output_storage_for", lambda settings, storage: None)
    args = argparse.Namespace(
        saved_group=None, limit=None, concurrency=1, dry_run=False
    )

    assert await cli._run_trial_records_backfill(args) == 0

    assert save.await_count == 2
    assert all(call.kwargs["secrets"] is store for call in save.await_args_list)


async def test_the_records_backfill_builds_no_secret_store_on_a_dry_run(monkeypatch):
    """A dry run reads no secret, so it must not need the secret store's credentials."""

    @asynccontextmanager
    async def scope():
        """A mocked session."""
        yield AsyncMock()

    def refuse(settings):
        """Fail the test if the store is built."""
        raise AssertionError("the secret store was built")

    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(
        cli, "trials_missing_records", AsyncMock(return_value=[uuid4()])
    )
    monkeypatch.setattr(cli, "build_secret_store", refuse)
    args = argparse.Namespace(saved_group=None, limit=5, concurrency=2, dry_run=True)

    assert await cli._run_trial_records_backfill(args) == 0


async def test_the_records_backfill_builds_no_secret_store_with_nothing_to_copy(
    monkeypatch,
):
    """A backfill that finds no trial saves nothing, so it must not need the secret
    store's credentials."""

    @asynccontextmanager
    async def scope():
        """A mocked session."""
        yield AsyncMock()

    def refuse(settings):
        """Fail the test if the store is built."""
        raise AssertionError("the secret store was built")

    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "trials_missing_records", AsyncMock(return_value=[]))
    monkeypatch.setattr(cli, "build_secret_store", refuse)
    monkeypatch.setattr(cli, "build_object_storage", lambda settings: object())
    monkeypatch.setattr(cli, "lane_output_storage_for", lambda settings, storage: None)
    args = argparse.Namespace(saved_group=None, limit=5, concurrency=2, dry_run=False)

    assert await cli._run_trial_records_backfill(args) == 0


async def test_the_records_backfill_builds_no_secret_store_for_a_bad_limit(
    monkeypatch,
):
    """A rejected --limit exits 2 before any secret store is built."""

    def refuse(settings):
        """Fail the test if the store is built."""
        raise AssertionError("the secret store was built")

    monkeypatch.setattr(cli, "build_secret_store", refuse)
    args = argparse.Namespace(saved_group=None, limit=0, concurrency=2, dry_run=False)

    assert await cli._run_trial_records_backfill(args) == 2


async def test_the_worker_refresh_re_reads_every_stale_trace_and_logs_failures(
    monkeypatch, caplog
):
    """The start-up refresh saves each stale trial and keeps going past a failure."""
    from ge_api.services.trace_metrics_refresh import refresh_stale_metrics

    ids = [uuid4(), uuid4()]
    save = AsyncMock(side_effect=[RuntimeError("storage down"), {"state": "available"}])
    monkeypatch.setattr(
        trace_metrics_refresh, "trials_missing_metrics", AsyncMock(return_value=ids)
    )
    monkeypatch.setattr(trace_metrics_refresh, "save_trial_metrics", save)

    class _Session:
        """A session and its `begin()` as plain async contexts."""

        def __init__(self) -> None:
            """A session whose rollback and commit are recorded."""
            self.rollback = AsyncMock()
            self.commit = AsyncMock()

        def begin(self) -> "_Session":
            """Itself, as a transaction context."""
            return self

        async def __aenter__(self) -> "_Session":
            """Enter as itself."""
            return self

        async def __aexit__(self, *exc: object) -> bool:
            """Let any exception propagate."""
            return False

    outcomes = await refresh_stale_metrics(
        _Session, storage=None, lane_output_storage=None
    )
    trace_metrics_refresh.trials_missing_metrics.assert_awaited_once()
    assert trace_metrics_refresh.trials_missing_metrics.await_args.kwargs == {
        "stored_only": True
    }
    assert save.await_count == 2
    assert outcomes == {"failed": 1, "available": 1}
    assert str(ids[0]) in caplog.text


async def test_the_records_refresh_finishes_what_a_copy_left(
    session, monkeypatch, caplog
):
    """The start-up pass reads only trials a copy started, and survives a failed one."""
    from test_score_projection import _sessions

    from ge_api.services import trial_records

    ids = [uuid4(), uuid4()]
    missing = AsyncMock(return_value=ids)
    save = AsyncMock(side_effect=[RuntimeError("storage down"), {"state": "available"}])
    monkeypatch.setattr(trial_records, "trials_missing_records", missing)
    monkeypatch.setattr(trial_records, "save_trial_records", save)

    outcomes = await trial_records.refresh_stale_records(
        _sessions(session), storage=None, lane_output_storage=None, secrets=None
    )

    assert missing.await_args.kwargs == {"stored_only": True}
    assert outcomes == {"failed": 1, "available": 1}
    assert f"trial records refresh failed trial={ids[0]}" in caplog.text


async def test_a_version_bump_copies_two_trials_at_a_time(monkeypatch):
    """A bump rewrites every record, so the pass must not burst the database."""
    from ge_api.services import trial_records

    refresh = AsyncMock()
    monkeypatch.setattr(trial_records, "refresh_stale", refresh)

    await trial_records.refresh_stale_records(
        None, storage=None, lane_output_storage=None, secrets=None
    )

    assert refresh.await_args.kwargs["concurrency"] == 2


async def test_the_worker_refresh_survives_a_save_that_closes_its_session(
    session, monkeypatch
):
    """`save_trial_metrics` closes its session for artifact I/O; the refresh's own
    per-trial scope must still finish on a real sessionmaker."""
    from test_score_projection import _sessions

    from ge_api.services.trace_metrics_refresh import refresh_stale_metrics

    async def save(trial_session, trial_id, **_kwargs):
        """Close for artifact I/O, then read and commit, as `_project_metrics` does."""
        await trial_session.close()
        await trial_session.execute(sa.text("SELECT 1"))
        await trial_session.commit()
        return {"state": "available"}

    monkeypatch.setattr(
        trace_metrics_refresh,
        "trials_missing_metrics",
        AsyncMock(return_value=[uuid4()]),
    )
    monkeypatch.setattr(trace_metrics_refresh, "save_trial_metrics", save)
    outcomes = await refresh_stale_metrics(
        _sessions(session), storage=None, lane_output_storage=None
    )
    assert outcomes == {"available": 1}


async def test_a_failed_commit_is_counted_and_the_other_trials_still_save():
    """A scope whose commit fails reports and counts that trial; no error escapes."""
    from ge_api.services.trace_metrics import refresh_trials

    ids = [uuid4(), uuid4()]
    commits = iter([RuntimeError("commit lost"), None])

    @asynccontextmanager
    async def scope():
        """A session whose first commit-on-exit fails."""
        session = AsyncMock()
        yield session
        if (error := next(commits)) is not None:
            raise error

    reported: list = []
    outcomes = await refresh_trials(
        scope,
        ids,
        saver=AsyncMock(return_value={"state": "available"}),
        storage=None,
        lane_output_storage=None,
        concurrency=1,
        report=lambda trial_id, exc: reported.append(trial_id),
    )
    assert outcomes == {"failed": 1, "available": 1}
    assert reported == [ids[0]]


async def test_the_refresh_runs_a_fixed_pool_not_a_task_per_trial():
    """A large backlog keeps `concurrency` tasks alive, not one per stale trial."""
    import asyncio

    from ge_api.services.trace_metrics import refresh_trials

    live: list[int] = []

    async def save(*_args, **_kwargs):
        """Record how many tasks exist while a save runs."""
        live.append(len(asyncio.all_tasks()))
        await asyncio.sleep(0)
        return {"state": "available"}

    @asynccontextmanager
    async def scope():
        """A mocked session per trial."""
        yield AsyncMock()

    outcomes = await refresh_trials(
        scope,
        [uuid4() for _ in range(200)],
        saver=save,
        storage=None,
        lane_output_storage=None,
        concurrency=4,
        report=lambda *_: None,
    )
    assert outcomes == {"available": 200}
    assert max(live) <= 4 + 1
