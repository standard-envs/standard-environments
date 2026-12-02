"""Run ends: a run's last job, or a retry decision that leaves nothing going, asks the
boards that count it for a rebuild, once per run."""

from __future__ import annotations

import asyncio
from uuid import uuid4

import sqlalchemy as sa
from analyze_board_support import _scored
from custom_benchmark_rounds_api_support import (
    FINISHED,
    OWNER,
    _benchmark,
    _trial,
)
from custom_benchmark_rounds_api_support import (
    _group as _run_group,
)
from dataset_reads_api_support import _run
from leaderboard_groups_kept_support import _save, _settings
from leaderboard_groups_support import comparison_document
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import (
    JobSubmission,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptInitialJob,
    RunGroupAttemptSlot,
    RunGroupJob,
    RunGroupSampleOrdinal,
    RunGroupTarget,
    ScoreRefreshQueue,
    Task,
    User,
)
from ge_api.services import run_ends, score_projection
from ge_api.services.analyze_rebuild import REBUILD_KEY, RUN_FINISHED_KEY
from ge_api.services.run_ends import runs_ended
from ge_api.services.run_group_retries import schedule_automatic_run_group_retries
from ge_api.services.score_projection import QUEUE_COLUMNS, drain, project_pending
from ge_api.testing import drain_queued, drain_score_queue
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus


async def _saved_group(client, session, benchmark, name: str = "Group 2") -> str:  # noqa: ANN001
    """Save a comparison group over every member, as the editor does: its id."""
    settings = await _settings(client, benchmark)
    group = comparison_document(
        settings, name=name, task_version_to=1, harness_versions={"codex": ["1.0.0"]}
    )
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    await drain_score_queue(session)
    return group["group_id"]


async def _slot(session, group, task, job, target=0) -> None:  # noqa: ANN001
    """Give *job* its logical slot in the run, as `finalize_run_group` records it; a
    second model of the run sits on its own *target*."""
    if await session.get(RunGroupTarget, (group.group_id, target)) is None:
        session.add(
            RunGroupTarget(
                group_id=group.group_id,
                ordinal=target,
                harness="codex",
                model_name=f"m{target}" if target else "m",
            )
        )
    if await session.get(RunGroupSampleOrdinal, (group.group_id, 0)) is None:
        session.add(
            RunGroupSampleOrdinal(
                group_id=group.group_id, sample_ordinal=0, n_attempts=group.n_attempts
            )
        )
    await session.flush()
    slot = RunGroupAttemptSlot(
        slot_id=uuid4(),
        group_id=group.group_id,
        task_id=task.task_id,
        target_ordinal=target,
        sample_ordinal=0,
    )
    session.add(slot)
    await session.flush()
    ids = dict(slot_id=slot.slot_id, group_id=group.group_id, task_id=task.task_id)
    session.add(RunGroupAttemptInitialJob(**ids, job_id=job.job_id))
    session.add(RunGroupAttemptExecution(**ids, attempt_number=0, job_id=job.job_id))
    await session.flush()
    session.add(
        RunGroupAttemptCurrentExecution(
            slot_id=slot.slot_id, attempt_number=0, job_id=job.job_id
        )
    )
    await session.flush()


def _fail_retryably(job) -> None:  # noqa: ANN001
    """Fail *job* as a rate limit does: a reason the automatic scheduler decides on."""
    job.status = RunStatus.FAILED
    job.failure_stage, job.failure_reason = "agent", "rate_limit"
    job.failure_retryable = True


async def _asked(session, job) -> set:  # noqa: ANN001
    """The owners a drain of *job*'s queued change asks for as its run's end, past the
    gap, as a commit does."""
    info = session.sync_session.info
    info.pop(REBUILD_KEY, None)
    info.pop(RUN_FINISHED_KEY, None)
    await session.flush()
    queued = (
        await session.execute(
            sa.select(*QUEUE_COLUMNS).where(ScoreRefreshQueue.job_id == job.job_id)
        )
    ).all()
    assert queued, "the job's change queued nothing"
    await drain_queued(session, queued)
    return set(info.pop(RUN_FINISHED_KEY, set()))


async def _ended_run(client, session):  # noqa: ANN001, ANN202
    """A saved group over a benchmark with a finished run: the benchmark, its tasks,
    the run group and the group's id."""
    benchmark, tasks, launch = await _scored(session)
    await drain_score_queue(session)
    group = await _saved_group(client, session, benchmark)
    return benchmark, tasks, launch, group






















async def _finished_run_and_a_running_one(isolated_engine):  # noqa: ANN001
    """A finished run and a running one on one benchmark."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with sessions() as session, session.begin():
        session.add(User(user_id=OWNER, role=Role.CONTRIBUTOR, is_active=True))
    async with sessions() as session, session.begin():
        benchmark, tasks = await _benchmark(session, 2)
        planned_run = await _run_group(session, benchmark, [tasks[0]])
        late_run = await _run_group(session, benchmark, [tasks[1]])
        planned, _ = await _trial(session, planned_run, tasks[0])
        await _slot(session, planned_run, tasks[0], planned)
        late, _ = await _trial(session, late_run, tasks[1])
        late.status = RunStatus.RUNNING
        await _slot(session, late_run, tasks[1], late)
        await session.flush()
        await session.execute(
            sa.delete(ScoreRefreshQueue).where(ScoreRefreshQueue.job_id == late.job_id)
        )
    return sessions, planned, late, planned_run, late_run


def _closed_sets(monkeypatch):  # noqa: ANN001
    """Each closed set `runs_ended` returned, and that call's going flag."""
    recorded: list[set] = []
    goings: list[bool] = []
    real_ended = run_ends.runs_ended

    async def record(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        """The closed set and going flag `runs_ended` returned."""
        closed, going = await real_ended(*args, **kwargs)
        recorded.append(closed)
        goings.append(going)
        return closed, going

    monkeypatch.setattr(run_ends, "runs_ended", record)
    return recorded, goings






