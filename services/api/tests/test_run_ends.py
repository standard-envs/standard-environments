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


async def test_a_job_in_no_run_asks_within_the_gap(client, session, users):
    """A job in no run ends nothing, so a burst on one owner shares passes."""
    _, tasks, launch, _ = await _ended_run(client, session)
    job, _ = await _trial(session, launch, tasks[0], model="model-c")
    assert await _asked(session, job) == set()


async def test_only_the_last_job_of_a_run_asks_as_its_end(client, session, users):
    """A 258-job run ends once, not once per job."""
    benchmark, tasks, launch, _ = await _ended_run(client, session)
    first, _ = await _trial(session, launch, tasks[0], model="model-c")
    second, _ = await _trial(session, launch, tasks[1], model="model-c")
    await _slot(session, launch, tasks[0], first)
    await _slot(session, launch, tasks[1], second)
    second.status = RunStatus.RUNNING
    await session.flush()

    assert await _asked(session, first) == set()

    second.status = RunStatus.SUCCEEDED
    await session.flush()

    assert await _asked(session, second) == {("benchmark", benchmark.benchmark_id)}


async def test_a_drain_reads_its_runs_end_once(client, session, users, monkeypatch):
    """The board marks and the rebuild ask share one read of the run's end."""
    _, tasks, launch, _ = await _ended_run(client, session)
    job, _ = await _trial(session, launch, tasks[0], model="model-c")
    await _slot(session, launch, tasks[0], job)
    await session.flush()
    reads: list[bool] = []
    original = run_ends._closed_runs

    async def counted(active, jobs, *, take_turns, planned=None):
        """Count each read of the runs' end, then read it."""
        reads.append(take_turns)
        return await original(active, jobs, take_turns=take_turns, planned=planned)

    monkeypatch.setattr(run_ends, "_closed_runs", counted)
    await drain_score_queue(session, rebuild=False)

    assert reads == [True]


async def test_a_run_ending_on_a_job_with_no_trial_still_asks(client, session, users):
    """79 of 356 production runs end on a job with no trial; each still finished, and
    the boards counting its scored jobs ask."""
    benchmark, tasks, launch, _ = await _ended_run(client, session)
    scored, _ = await _trial(session, launch, tasks[0], model="model-c")
    await _slot(session, launch, tasks[0], scored)
    job = await _run(session, tasks[1], status=RunStatus.RUNNING, submitted_by=OWNER)
    session.add(
        RunGroupJob(
            group_id=launch.group_id, task_id=tasks[1].task_id, job_id=job.job_id
        )
    )
    await session.flush()
    await _slot(session, launch, tasks[1], job)
    assert await _asked(session, scored) == set()
    job.status = RunStatus.CANCELLED
    await session.flush()

    assert await _asked(session, job) == {("benchmark", benchmark.benchmark_id)}


async def test_a_job_still_ingesting_keeps_the_run_open(client, session, users):
    """Harbor's proof lands before the results do, and `status` waits for them."""
    _, tasks, launch, _ = await _ended_run(client, session)
    done, _ = await _trial(session, launch, tasks[0], model="model-c")
    await _slot(session, launch, tasks[0], done)
    ingesting, _ = await _trial(session, launch, tasks[1], model="model-c")
    await _slot(session, launch, tasks[1], ingesting)
    ingesting.status = RunStatus.RUNNING
    ingesting.terminal_status = RunStatus.SUCCEEDED

    assert await _asked(session, done) == set()


async def test_a_retry_still_running_keeps_the_run_open(client, session, users):
    """A replacement job has no `run_group_jobs` row, and its run is not finished."""
    _, tasks, launch, _ = await _ended_run(client, session)
    failed, _ = await _trial(session, launch, tasks[0], model="model-c", failed=True)
    await _slot(session, launch, tasks[0], failed)
    retry, _ = await _trial(session, launch, tasks[0], model="model-c", member=False)
    current = await session.scalar(
        sa.select(RunGroupAttemptCurrentExecution).where(
            RunGroupAttemptCurrentExecution.job_id == failed.job_id
        )
    )
    slot = current.slot_id
    session.add(
        RunGroupAttemptExecution(
            slot_id=slot,
            group_id=launch.group_id,
            task_id=tasks[0].task_id,
            attempt_number=1,
            job_id=retry.job_id,
            predecessor_attempt_number=0,
            predecessor_job_id=failed.job_id,
        )
    )
    await session.flush()
    current.attempt_number, current.job_id = 1, retry.job_id
    retry.status = RunStatus.RUNNING
    await session.flush()

    assert await _asked(session, failed) == set()


async def test_a_failure_awaiting_its_retry_decision_keeps_the_run_open(
    client, session, users
):
    """`status` flips before `finish` decides, so this ask would always come early."""
    _, tasks, launch, _ = await _ended_run(client, session)
    job, _ = await _trial(session, launch, tasks[0], model="model-c", failed=True)
    await _slot(session, launch, tasks[0], job)
    _fail_retryably(job)

    assert await _asked(session, job) == set()


async def test_a_retry_decision_that_replaces_nothing_asks(client, session, users):
    """92 of 220 production decisions left no replacement whose end could ask."""
    benchmark, tasks, launch, _ = await _ended_run(client, session)
    job, _ = await _trial(session, launch, tasks[0], model="model-c", failed=True)
    await _slot(session, launch, tasks[0], job)
    _fail_retryably(job)
    await session.flush()
    session.sync_session.info.pop(REBUILD_KEY, None)

    result = await schedule_automatic_run_group_retries(
        session, now=FINISHED, limit=1, source_job_ids=[job.job_id]
    )

    assert result.refused == 1
    assert session.sync_session.info.pop(REBUILD_KEY) == {
        ("benchmark", benchmark.benchmark_id)
    }


async def test_a_closed_run_ends_beside_a_run_still_going(client, session, users):
    """One commit can hold jobs of two runs; the one going holds only itself."""
    benchmark, tasks, launch, _ = await _ended_run(client, session)
    closed, _ = await _trial(session, launch, tasks[0], model="model-c")
    await _slot(session, launch, tasks[0], closed)
    other = await _run_group(session, benchmark, tasks)
    ended, _ = await _trial(session, other, tasks[0], model="model-d")
    await _slot(session, other, tasks[0], ended)
    going, _ = await _trial(session, other, tasks[1], model="model-d")
    await _slot(session, other, tasks[1], going)
    going.status = RunStatus.RUNNING
    await session.flush()

    assert await runs_ended(session, {closed.job_id, ended.job_id}) == (
        {launch.group_id},
        False,
    )


async def test_two_last_jobs_committing_together_end_the_run_once(
    isolated_engine,
) -> None:
    """Each of two commits would read the other job as running and neither would end
    the run; with the lock the second waits for the first and reads it finished."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with sessions() as session, session.begin():
        session.add(User(user_id=OWNER, role=Role.CONTRIBUTOR, is_active=True))
    async with sessions() as session, session.begin():
        benchmark, tasks = await _benchmark(session, 2)
        run = await _run_group(session, benchmark, tasks)
        jobs = []
        for task in tasks:
            job, _ = await _trial(session, run, task)
            job.status = RunStatus.RUNNING
            await _slot(session, run, task, job)
            jobs.append(job)

    async def finish(job_session, job):  # noqa: ANN001, ANN202
        """Finish *job* and read its run's end, leaving the transaction open as a
        drain does."""
        await job_session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job.job_id)
            .values(status=RunStatus.SUCCEEDED)
        )
        # `before_commit` (`db/session.py:171`) projects the change before any ask, so
        # a commit takes its families before its run turns.
        await project_pending(job_session)
        return (await runs_ended(job_session, {job.job_id}))[0]

    async with sessions() as first, sessions() as second:
        assert await finish(first, jobs[0]) == set()
        waiting = asyncio.create_task(finish(second, jobs[1]))
        await asyncio.sleep(0.2)
        assert not waiting.done(), "the second commit read before the first finished"
        await first.commit()
        assert await waiting == {run.group_id}
        await second.commit()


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


async def test_a_run_finishing_after_the_plan_stays_going(
    isolated_engine, monkeypatch
) -> None:
    """The pass completes; the run already in the plan closes and the one that
    finished after it stays going."""
    (
        sessions,
        planned,
        late,
        planned_run,
        late_run,
    ) = await _finished_run_and_a_running_one(isolated_engine)
    recorded, _ = _closed_sets(monkeypatch)
    calls = 0
    real_finished = run_ends._finished

    async def finish(session, jobs):  # noqa: ANN001, ANN202
        """On the re-read, commit the late job's status outside this transaction."""
        nonlocal calls
        calls += 1
        if calls == 2:
            async with isolated_engine.begin() as conn:
                await conn.execute(
                    sa.text(
                        "UPDATE job_submissions SET status = "
                        "'succeeded'::run_status "
                        "WHERE job_id = CAST(:job AS uuid)"
                    ),
                    {"job": late.job_id},
                )
        return await real_finished(session, jobs)

    monkeypatch.setattr(run_ends, "_finished", finish)
    async with sessions() as session, session.begin():
        await run_ends.ask_after_retry_decisions(session, {planned.job_id, late.job_id})
    assert planned_run.group_id in recorded[0]
    assert late_run.group_id not in recorded[0]


async def test_a_status_update_closes_the_run_the_plan_left_going(
    isolated_engine, monkeypatch
) -> None:
    """The other transaction commits the late job before the re-read, and its drain
    closes that run; this pass still closes only the run it planned."""
    (
        sessions,
        planned,
        late,
        planned_run,
        late_run,
    ) = await _finished_run_and_a_running_one(isolated_engine)
    recorded, _ = _closed_sets(monkeypatch)
    real_owners = run_ends.lock_family_owners
    started = False

    async def owners(session, families):  # noqa: ANN001, ANN202
        """Commit the late job's end before this pass takes its owner locks."""
        nonlocal started
        if not started:
            started = True
            # The writer's commit drains before this pass locks owners: both take the
            # same benchmark owner, and waiting while this pass holds it deadlocks.
            async with sessions() as other, other.begin():
                await other.execute(
                    sa.update(JobSubmission)
                    .where(JobSubmission.job_id == late.job_id)
                    .values(status=RunStatus.SUCCEEDED)
                )
        await real_owners(session, families)

    monkeypatch.setattr(run_ends, "lock_family_owners", owners)
    async with sessions() as session, session.begin():
        await run_ends.ask_after_retry_decisions(session, {planned.job_id, late.job_id})
    assert late_run.group_id in recorded[0]
    assert planned_run.group_id in recorded[1]
    assert late_run.group_id not in recorded[1]


async def test_a_drain_leaves_a_run_that_finishes_after_its_plan_going(
    isolated_engine, monkeypatch
) -> None:
    """The drain closes the run it planned; the late family's call stays going and
    its run stays out of this drain's closed set."""
    (
        sessions,
        planned,
        late,
        planned_run,
        late_run,
    ) = await _finished_run_and_a_running_one(isolated_engine)
    recorded, goings = _closed_sets(monkeypatch)
    real_lock = score_projection.lock_runs
    started = False

    async def lock(session, runs):  # noqa: ANN001, ANN202
        """Commit the late job's end after the plan is taken, before the re-read."""
        nonlocal started
        await real_lock(session, runs)
        if started:
            return
        started = True
        # A raw commit: a Session would drain this job with the plan already including
        # it, so dropping `planned` in `_decide` would still close the run.
        async with isolated_engine.begin() as conn:
            await conn.execute(
                sa.text(
                    "UPDATE job_submissions SET status = "
                    "'succeeded'::run_status "
                    "WHERE job_id = CAST(:job AS uuid)"
                ),
                {"job": late.job_id},
            )

    monkeypatch.setattr(score_projection, "lock_runs", lock)
    async with sessions() as session, session.begin():
        found = (
            await session.execute(
                sa.select(Task.task_id, Task.org, Task.name).where(
                    Task.task_id.in_((planned.task_id, late.task_id))
                )
            )
        ).all()
        tasks = {task_id: (org, name) for task_id, org, name in found}
        for job in (planned, late):
            org, name = tasks[job.task_id]
            session.add(
                ScoreRefreshQueue(
                    task_org=org, task_name=name, job_id=job.job_id, xact_id=0
                )
            )
        await session.flush()
        queued = (
            await session.execute(
                sa.select(*QUEUE_COLUMNS).where(
                    ScoreRefreshQueue.job_id.in_((planned.job_id, late.job_id))
                )
            )
        ).all()
        # Review (Devin, the failure count) does not hold: these asserts read the
        # sets `runs_ended` returned. Dropping `planned` put the late run in that
        # set and failed here. A later project error does not rewrite the decision,
        # and no recorded set fails the planned-run assert.
        await drain(session, queued)
    closed = set().union(*recorded)
    assert planned_run.group_id in closed
    assert late_run.group_id not in closed
    planned_going = [
        going
        for seen, going in zip(recorded, goings, strict=True)
        if planned_run.group_id in seen
    ]
    late_going = [
        going
        for seen, going in zip(recorded, goings, strict=True)
        if planned_run.group_id not in seen and late_run.group_id not in seen
    ]
    # The late family's own call is going: `_decide` holds its score mark on that flag.
    assert planned_going == [False]
    assert late_going == [True]
