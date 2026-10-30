"""An Analyze board is recalculated only when something it reads changed."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import sqlalchemy as sa
from test_analyze_board import _scored
from test_custom_benchmark_rounds_api import FINISHED, OWNER, _trial

from ge_api.db.tables import JobSubmission, RunGroupJob, ScoreRefreshQueue, Trial
from ge_api.services import analyze_stats
from ge_api.testing import drain_score_queue
from ge_core.ports.runner import RunStatus


def _count_group_builds(monkeypatch) -> list[int]:
    """A counter of `_refresh_group` calls, which only a rebuild makes."""
    calls: list[int] = []
    real = analyze_stats._refresh_group

    async def counted(*args, **kwargs):
        """Count, then build."""
        calls.append(1)
        return await real(*args, **kwargs)

    monkeypatch.setattr(analyze_stats, "_refresh_group", counted)
    return calls


async def _trialless_job(session, task, status):
    """A harbor job of the task's family with no trial, as a launch or a retry adds."""
    job = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=OWNER,
        task_id=task.task_id,
        status=status,
        harbor_job_config={},
        estimated_usd=None,
    )
    session.add(job)
    await session.flush()
    return job


async def test_a_new_job_with_no_trials_refreshes_no_board(session, users, monkeypatch):
    """A launch or an agent retry adds a job row, which changes no score."""
    _, tasks, _ = await _scored(session)
    await drain_score_queue(session)
    calls = _count_group_builds(monkeypatch)
    await _trialless_job(session, tasks[0], RunStatus.PENDING)
    await drain_score_queue(session)
    assert calls == []


async def test_cancelling_a_job_with_no_trials_refreshes_no_board(
    session, users, monkeypatch
):
    """The incident of 2026-10-30: 258 such cancels each rebuilt the whole board."""
    _, tasks, _ = await _scored(session)
    job = await _trialless_job(session, tasks[0], RunStatus.PENDING)
    await drain_score_queue(session)
    calls = _count_group_builds(monkeypatch)
    job.status = RunStatus.CANCELLED
    await session.flush()
    await drain_score_queue(session)
    assert calls == []
    queued = sa.select(sa.func.count(ScoreRefreshQueue.queue_id))
    assert await session.scalar(queued) == 0


async def test_a_new_scored_trial_refreshes_its_board(session, users, monkeypatch):
    """A real score change still recalculates the board in the commit."""
    _, tasks, group = await _scored(session)
    await drain_score_queue(session)
    calls = _count_group_builds(monkeypatch)
    await _trial(
        session,
        group,
        tasks[0],
        model="model-new",
        reward=0.5,
        finished_at=FINISHED + timedelta(hours=1),
    )
    await drain_score_queue(session)
    assert calls


async def test_a_purged_run_refreshes_its_board(session, users, monkeypatch):
    """A purge removes data from the board, so it recalculates at once."""
    _, _, _ = await _scored(session)
    await drain_score_queue(session)
    job = await session.get(
        JobSubmission, await session.scalar(sa.select(Trial.job_id).limit(1))
    )
    calls = _count_group_builds(monkeypatch)
    job.purged_at = datetime.now(UTC)
    await session.flush()
    await drain_score_queue(session)
    assert calls


async def test_a_deleted_run_refreshes_its_board(session, users, monkeypatch):
    """Deleting a run takes its stored rows with it, so no comparison can see the
    removal; a queue row whose job is gone counts as a change."""
    _, tasks, group = await _scored(session)
    job, trial = await _trial(session, group, tasks[0], model="model-z", reward=0.1)
    await drain_score_queue(session)
    calls = _count_group_builds(monkeypatch)
    session.add(
        ScoreRefreshQueue(
            task_org=tasks[0].org, task_name=tasks[0].name, job_id=job.job_id
        )
    )
    await session.execute(sa.delete(Trial).where(Trial.trial_id == trial.trial_id))
    await session.execute(
        sa.delete(RunGroupJob).where(RunGroupJob.job_id == job.job_id)
    )
    await session.execute(
        sa.delete(JobSubmission).where(JobSubmission.job_id == job.job_id)
    )
    await session.flush()
    await drain_score_queue(session)
    assert calls
