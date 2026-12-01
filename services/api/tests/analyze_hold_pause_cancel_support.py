"""A pause or cancel that ends a run for its boards: which passes it asks for, in which
lock order, and what a rollback leaves behind."""

from datetime import UTC, datetime

import sqlalchemy as sa
from analyze_board_support import THREE, _scored
from analyze_hold_during_run_support import LATE, _drained
from custom_benchmark_rounds_api_support import (
    _trial,
)
from test_analyze_board_marks import _trialless_job
from test_custom_benchmark_leaderboard import _launch
from test_public_benchmarks import _parts, _refresh
from test_run_ends import _fail_retryably, _slot

from ge_api.db.tables import (
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupJob,
)
from ge_api.services import (
    analyze_rebuild,
)
from ge_api.services.analyze_rebuild import (
    rebuild_owner,
)
from ge_api.services.public_benchmarks import ANALYSIS, MEASURES
from ge_api.services.run_group_summaries import refresh_group
from ge_api.services.run_groups import (
    cancel_run_group,
    pause_run_group,
    resume_run_group,
)
from ge_api.testing import (
    drain_score_queue,
    worker_sessions,
)
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus
from ge_worker.store import defer_unstarted_launch, nack, requeue_interrupted_launch


def _starts(monkeypatch):
    """Record the rebuilds each commit starts, as (owners, those past the gap)."""
    started = []

    def record(owners, run_finished=()):
        """Keep one commit's starts."""
        started.append((set(owners), set(run_finished)))

    monkeypatch.setattr(analyze_rebuild, "start_rebuilds", record)
    return started


async def _job(session, run, task, status):
    """A job of *run* on *task* in *status*, with no trial yet."""
    job = await _trialless_job(session, task, status)
    ids = dict(group_id=run.group_id, task_id=task.task_id)
    session.add(RunGroupJob(**ids, job_id=job.job_id))
    await _slot(session, run, task, job)
    return job


async def _paused_run(session, *, running):
    """A run with one scored job held on its board, one job queued and, with *running*,
    one still running; returns the benchmark, its tasks, the run and the running job."""
    benchmark, tasks, _ = await _scored(session, THREE)
    await drain_score_queue(session)
    run = await _launch(session, benchmark, tasks, tasks)
    await _job(session, run, tasks[2], RunStatus.PENDING)
    job = await _job(session, run, tasks[1], RunStatus.RUNNING) if running else None
    scored, _ = await _trial(session, run, tasks[0], model=LATE, reward=0.5)
    await _slot(session, run, tasks[0], scored)
    assert await _drained(session) == (set(), set())
    return benchmark, tasks, run, job


def _submitter(run):
    """The principal who launched *run*, who may pause, resume and cancel it."""
    return Principal(user_id=run.submitted_by, role=Role.CONTRIBUTOR)


async def _pause(session, run):
    """Commit Pause and then process the run group's summary ask."""
    await pause_run_group(session, run.group_id, _submitter(run))
    await refresh_group(session, run.group_id)
    await session.commit()


async def _cancel(session, run):
    """Cancel *run* as its submitter does, committing as the route does."""
    await cancel_run_group(session, run.group_id, _submitter(run))


async def _succeeded(session, job):
    """The runner's report that *job* succeeded."""
    # Review (setting the status by hand skips the runner's report path) does not hold:
    # the holds read only the job row's status, which the other tests here set by hand.
    job.status = RunStatus.SUCCEEDED


async def _interrupted(session, job):
    """The worker's requeue of a launch that never recorded its handle."""
    requeue_interrupted_launch(job)


async def _stopped_by_the_pause(session, job):
    """The worker's requeue of a claim the pause stopped before its launch."""
    await defer_unstarted_launch(session, job, error=None, retry_in_seconds=0)


async def _launch_failed(session, job):
    """The worker's requeue of a launch that failed with attempts to spare."""
    await nack(session, job, error="launch failed")


def _claim(job):
    """Set *job* as admission's claim leaves it: running, one attempt, a start time."""
    job.status, job.attempts, job.started_at = RunStatus.RUNNING, 1, datetime.now(UTC)


async def _queued(session, owner, run, tasks):
    """Nothing scored or finished yet: one queued job."""
    await _job(session, run, tasks[-1], RunStatus.PENDING)


async def _replace(session, run, task, failed):
    """Queue *failed*'s replacement on *task* as the retry scheduler writes it: a queued
    job that becomes the slot's current execution, with *failed* as its predecessor."""
    current = await session.scalar(
        sa.select(RunGroupAttemptCurrentExecution).where(
            RunGroupAttemptCurrentExecution.job_id == failed.job_id
        )
    )
    attempt = current.attempt_number
    retry = await _trialless_job(session, task, RunStatus.PENDING)
    session.add(
        RunGroupAttemptExecution(
            slot_id=current.slot_id,
            group_id=run.group_id,
            task_id=task.task_id,
            attempt_number=attempt + 1,
            job_id=retry.job_id,
            predecessor_attempt_number=attempt,
            predecessor_job_id=failed.job_id,
        )
    )
    await session.flush()
    current.attempt_number, current.job_id = attempt + 1, retry.job_id
    await session.flush()


async def _retrying(session, owner, run, tasks):
    """A scored attempt failed retryably, and its queued replacement is the slot's
    current job, as the retry scheduler writes it."""
    failed, _ = await _trial(session, run, tasks[0], model=LATE, failed=True)
    await _slot(session, run, tasks[0], failed)
    _fail_retryably(failed)
    assert await _drained(session) == (set(), set())
    await _replace(session, run, tasks[0], failed)


async def _running(session, owner, run, tasks):
    """A queued job, and one whose trial landed while it still runs: results land
    before the status."""
    await _job(session, run, tasks[-1], RunStatus.PENDING)
    job, _ = await _trial(session, run, tasks[0], model=LATE, reward=0.5)
    job.status = RunStatus.RUNNING
    await _slot(session, run, tasks[0], job)
    assert await _drained(session) == (set(), set())


async def _ended(session, owner, run, tasks):
    """Every job finished: the run's end asked, and its pass built."""
    job, _ = await _trial(session, run, tasks[0], model=LATE, reward=0.5)
    await _slot(session, run, tasks[0], job)
    assert await _drained(session) == ({owner}, {owner})


async def _paused_before(session, owner, run, tasks):
    """Paused once over a held score, built, and resumed with nothing scored since."""
    await _retrying(session, owner, run, tasks)
    await _pause(session, run)
    await rebuild_owner(worker_sessions(session), *owner)
    await resume_run_group(session, run.group_id, _submitter(run))


async def _held_parts(session, listing):
    """The listing's analysis and measures parts after a pass over it."""
    await _refresh(session, listing)
    parts = await _parts(session, listing)
    return {part: parts[part] for part in (ANALYSIS, MEASURES)}
