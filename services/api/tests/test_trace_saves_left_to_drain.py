"""A re-read trace leaves its score row to the drain, which projects only the saved
trials' jobs; the save at a run's finish still projects in its own commit."""

from collections import namedtuple
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.services import (
    score_drain,
    score_projection,
    trace_metrics,
    trace_metrics_refresh,
)

#: One `score_refresh_queue` row as `project_pending` reads it.
Row = namedtuple(
    "Row", "queue_id task_org task_name job_id queued_by_insert drain_only in_commit"
)


def _trace_row() -> Row:
    """The row a re-read trace queues: its trial's job, by an update."""
    return Row(1, "org", "task", uuid4(), False, False, True)


@pytest.fixture
def commit(monkeypatch):
    """Run `project_pending` as a commit would; return its drain ask and projection."""

    async def run(session: MagicMock, *, starter: bool) -> tuple[bool, bool]:
        """Whether this commit asked for the drain, and whether it projected."""
        drain = AsyncMock()
        monkeypatch.setattr(score_projection, "can_drain", lambda: starter)
        monkeypatch.setattr(score_projection, "drain", drain)
        # A private job's updated row counts as a removal, which projects at once.
        monkeypatch.setattr(score_projection, "_removes", AsyncMock(return_value=True))
        await score_projection.project_pending(session)
        asked = session.sync_session.info.pop(score_drain.DRAIN_KEY, False)
        return asked, bool(drain.await_count)

    return run


def _session(rows: list[Row]) -> MagicMock:
    """A session whose commit finds *rows* queued."""
    info: dict[str, Any] = {}
    session = MagicMock(info=info, sync_session=MagicMock(info=info))
    session.flush = AsyncMock()
    session.execute = AsyncMock(return_value=MagicMock(all=lambda: rows))
    return session


async def test_a_left_commit_asks_the_drain_and_projects_nothing(commit) -> None:
    """Only the marked commit waits, a private job's too; the session's next one
    projects as any other does."""
    session = _session([_trace_row()])
    score_drain.leave_to_drain(session)

    assert await commit(session, starter=True) == (True, False)
    assert await commit(session, starter=True) == (False, True)


def _marked(session: MagicMock) -> list[list[int]]:
    """The queue ids each UPDATE of *session* marks as `drain_only`."""
    found = []
    for call in session.execute.await_args_list:
        compiled = call.args[0].compile(dialect=postgresql.dialect())
        if str(compiled).startswith("UPDATE score_refresh_queue SET drain_only="):
            assert compiled.params["drain_only"] is True
            found.append(compiled.params["queue_id_1"])
    return found


async def test_a_left_commit_marks_only_its_own_job_rows_as_re_reads(commit) -> None:
    """The drain takes a marked row after people's changes, so another commit's row and
    a family-wide row keep their place."""
    mine = _trace_row()
    earlier = mine._replace(queue_id=2, in_commit=False)
    whole = mine._replace(queue_id=3, job_id=None)
    session = _session([mine, earlier, whole])
    score_drain.leave_to_drain(session)
    await commit(session, starter=True)

    assert _marked(session) == [[1]]


async def test_an_ordinary_commit_marks_no_row(commit) -> None:
    """A run's own trace save, not left to the drain, is no re-read."""
    session = _session([_trace_row()])
    await commit(session, starter=True)

    assert _marked(session) == []


async def test_a_left_commit_projects_where_no_drain_can_be_asked(commit) -> None:
    """The backfill command names no drain, so its rows project in its commit."""
    session = _session([_trace_row()])
    score_drain.leave_to_drain(session)

    assert await commit(session, starter=False) == (False, True)
    assert _marked(session) == []


async def test_the_start_pass_leaves_each_save_to_the_drain(
    commit, monkeypatch
) -> None:
    """Every trial the pass re-reads commits without projecting."""
    seen: list[tuple[bool, bool]] = []

    async def project(session: Any, *_: Any, **__: Any) -> dict[str, Any]:
        """Stand in for the read and commit its store."""
        seen.append(await commit(session, starter=True))
        return {"state": "available"}

    @asynccontextmanager
    async def sessions() -> AsyncIterator[MagicMock]:
        """A new session per trial."""
        session = _session([_trace_row()])
        session.commit = AsyncMock()
        yield session

    monkeypatch.setattr(trace_metrics, "_project_metrics", project)
    monkeypatch.setattr(
        trace_metrics_refresh,
        "trials_missing_metrics",
        AsyncMock(return_value=[uuid4(), uuid4()]),
    )
    await trace_metrics_refresh.refresh_stale_metrics(
        sessions, storage=None, lane_output_storage=None
    )

    assert seen == [(True, False), (True, False)]


@pytest.mark.parametrize(
    ("read", "expected"), [(True, (True, False)), (False, (False, True))]
)
async def test_a_page_read_is_left_to_the_drain_and_a_run_finish_is_not(
    commit, monkeypatch, read, expected
) -> None:
    """A reader never waits for the projection; a finished run's scores show at once."""
    seen: list[tuple[bool, bool]] = []

    async def project(session: Any, *_: Any, **__: Any) -> dict[str, Any]:
        """Stand in for the read and commit its store."""
        seen.append(await commit(session, starter=True))
        return {"state": "available"}

    monkeypatch.setattr(trace_metrics, "_project_metrics", project)
    session, trial_id = _session([_trace_row()]), uuid4()
    if read:
        await trace_metrics.read_metrics(session, None, trial_id, None, None, None)
    else:
        await trace_metrics.save_trial_metrics(session, trial_id)

    assert seen == [expected]


async def test_the_drain_projects_only_the_saved_trials_jobs(monkeypatch) -> None:
    """Several saves of one family project together, and neither the read nor the
    delete reaches the family's other jobs, whose older trace values stay."""
    saved, scopes = sorted([uuid4(), uuid4()]), []

    async def compute(_session: Any, _org: str, _name: str, jobs: Any) -> Any:
        """Record the jobs read and project nothing."""
        scopes.append(jobs)
        return score_projection.FamilyProjection({}, {}, {}, {})

    monkeypatch.setattr(score_projection, "compute_family", compute)
    monkeypatch.setattr(
        score_projection, "lineage_jobs", AsyncMock(side_effect=lambda _s, jobs: jobs)
    )
    for name in (
        "lock_families",
        "_write_projection",
        "refresh_seat_ttft",
        "_advance_projection_maxima",
    ):
        monkeypatch.setattr(score_projection, name, AsyncMock())
    monkeypatch.setattr(
        score_projection, "_projection_maxima", AsyncMock(return_value={})
    )
    session = MagicMock(scalars=AsyncMock(return_value=[]), execute=AsyncMock())
    await score_projection.project_changes(
        session, [("org", "task", job) for job in saved]
    )

    assert scopes == [saved]
    deletes = [
        str(call.args[0].compile(dialect=postgresql.dialect()))
        for call in session.execute.await_args_list
    ]
    [values] = [sql for sql in deletes if "DELETE FROM trial_metric_values" in sql]
    assert "trial_outcomes.job_id = ANY" in values
