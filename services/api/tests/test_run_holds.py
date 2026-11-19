"""PR 15 holds: a narrowing write holds its runs and deletes their keys in its own
commit, and the pass rewrites them and deletes the hold in one commit."""

import asyncio
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_custom_benchmark_rounds_api import OWNER, _benchmark, _group
from test_custom_benchmark_rounds_api import _trial as _graded_trial
from test_run_withheld import _answer_asks, _asked, _public_run

from ge_api.db.tables import (
    RunGroup,
    RunGroupJob,
    RunGroupTask,
    RunListAsk,
    RunListHold,
    RunListKey,
    Skill2EnvGeneration,
    Skill2EnvSource,
    Skill2EnvTaskOrigin,
    Task,
    Trial,
    User,
)
from ge_api.services import run_list_rows as stored
from ge_api.services.score_projection import drain_queued
from ge_api.testing import worker_sessions
from ge_core.models.task import TaskVisibility
from ge_core.models.trial import CostMeasurementSource
from ge_core.ports.identity import Role


async def _keys(session, job_id: UUID) -> set[str]:
    """The keys *job_id*'s stored row is read through."""
    return set(
        await session.scalars(
            sa.select(RunListKey.key).where(RunListKey.job_id == job_id)
        )
    )


async def _held(session) -> set[UUID]:
    """The runs with an outstanding hold."""
    return set(await session.scalars(sa.select(RunListHold.job_id)))


async def test_a_task_gone_private_holds_its_run_and_drops_its_keys_in_that_write(
    session, users
) -> None:
    """The narrowing flush itself holds the run and deletes every key, so no reader's
    `exists` matches it before the pass; the pass gives back only the narrower keys."""
    job, _trial, task = await _public_run(session)
    before = await _keys(session, job.job_id)
    assert "audience:public" in before

    task.visibility = TaskVisibility.PRIVATE
    await session.flush()

    assert await _held(session) == {job.job_id}
    assert await _keys(session, job.job_id) == set()

    await _answer_asks(session)

    after = await _keys(session, job.job_id)
    assert await _held(session) == set()
    assert after and "audience:public" not in after
    assert f"user:{job.submitted_by}" in after


async def test_the_pass_gives_back_the_keys_of_a_held_run_whose_row_did_not_change(
    session, users
) -> None:
    """A trial turned owner-only and back holds the run twice and ends where it began,
    so its digest does not move; the pass must still rewrite its keys."""
    job, trial, _task = await _public_run(session)
    before = await _keys(session, job.job_id)

    trial.owner_only = True
    await session.flush()
    trial.owner_only = False
    await session.flush()
    assert await _keys(session, job.job_id) == set()

    await _answer_asks(session)

    assert await _held(session) == set()
    assert await _keys(session, job.job_id) == before


async def test_a_failed_pass_leaves_the_run_held_and_the_next_pass_gives_it_back(
    session, users, monkeypatch
) -> None:
    """While its pass fails the held run stays out of every reader's view, hold and ask
    kept; the next drain, once the failure clears, rewrites it and drops the hold."""
    job, _trial, task = await _public_run(session)
    task.visibility = TaskVisibility.PRIVATE
    await session.flush()
    calculate = stored.calculate_runs

    async def fails(db, job_ids):
        """Fail every pass that includes the held run."""
        if job.job_id in job_ids:
            raise RuntimeError("the pass broke")
        return await calculate(db, job_ids)

    monkeypatch.setattr(stored, "calculate_runs", fails)
    await _answer_asks(session)

    assert job.job_id in await _asked(session)
    assert await _held(session) == {job.job_id}
    assert await _keys(session, job.job_id) == set()

    monkeypatch.setattr(stored, "calculate_runs", calculate)
    assert await stored.drain_run_asks(worker_sessions(session)) == (True, False)

    assert await _held(session) == set()
    assert f"user:{job.submitted_by}" in await _keys(session, job.job_id)


async def test_a_narrowing_commit_racing_a_pass_cannot_restore_its_keys(
    isolated_engine, monkeypatch
) -> None:
    """A writer waits for a pass's shared lock, then deletes the pass's stale keys."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as setup, setup.begin():
        setup.add(User(user_id=OWNER, role=Role.CONTRIBUTOR))
        await setup.flush()
        benchmark, tasks = await _benchmark(setup, 1)
        task = tasks[0]
        task.visibility = TaskVisibility.BENCHMARK
        group = await _group(setup, benchmark, tasks)
        job, trial = await _graded_trial(setup, group, task)
    await drain_queued(factory)
    await stored.drain_run_asks(factory)

    async with factory() as update, update.begin():
        await update.execute(
            sa.update(Trial)
            .where(Trial.trial_id == trial.trial_id)
            .values(
                cost_usd=1.0,
                cost_measurement_source=CostMeasurementSource.HARBOR_CONTEXT,
            )
        )
    async with factory() as queue:
        asks = list(
            (
                await queue.execute(
                    sa.select(RunListAsk.ask_id, RunListAsk.job_id).where(
                        RunListAsk.job_id == job.job_id
                    )
                )
            ).all()
        )
    assert asks

    calculated = asyncio.Event()
    release_store = asyncio.Event()
    calculate = stored.calculate_runs

    async def pause_after_calculate(db, job_ids):
        """Pause after the pass captured its public keys but before it stores them."""
        result = await calculate(db, job_ids)
        if job.job_id in job_ids:
            calculated.set()
            await release_store.wait()
        return result

    monkeypatch.setattr(stored, "calculate_runs", pause_after_calculate)
    worker = asyncio.create_task(stored._answer(factory, asks))
    writer_started = asyncio.Event()
    writer_done = asyncio.Event()

    async def make_private() -> None:
        """Make the task private in a transaction that races the paused pass."""
        async with factory() as writer, writer.begin():
            current = await writer.get(Task, task.task_id)
            assert current is not None
            current.visibility = TaskVisibility.PRIVATE
            writer_started.set()
            await writer.flush()
        writer_done.set()

    writer = asyncio.create_task(make_private())
    committed_before_store = False
    try:
        await asyncio.wait_for(calculated.wait(), timeout=10)
        await asyncio.wait_for(writer_started.wait(), timeout=10)
        try:
            await asyncio.wait_for(writer_done.wait(), timeout=2)
            committed_before_store = True
        except TimeoutError:
            pass
    finally:
        release_store.set()
    await worker
    await writer

    async with factory() as check:
        assert await _held(check) == {job.job_id}
        assert job.job_id in await _asked(check)
        assert await _keys(check, job.job_id) == set()
    assert not committed_before_store

    monkeypatch.setattr(stored, "calculate_runs", calculate)
    await stored.drain_run_asks(factory)
    async with factory() as check:
        keys = await _keys(check, job.job_id)
        assert await _held(check) == set()
        assert "audience:public" not in keys


@pytest.mark.parametrize("mutation", ["insert", "update"])
async def test_an_unapproved_group_task_holds_the_groups_runs(
    session, users, mutation
) -> None:
    """Adding or changing to an unapproved task removes existing group keys."""
    job, _trial, _task = await _public_run(session)
    group_id = await session.scalar(
        sa.select(RunGroup.group_id)
        .join(RunGroupJob, RunGroupJob.group_id == RunGroup.group_id)
        .where(RunGroupJob.job_id == job.job_id)
    )
    assert group_id is not None
    benchmark_id = await session.scalar(
        sa.select(RunGroup.custom_benchmark_id).where(RunGroup.group_id == group_id)
    )
    assert benchmark_id is not None
    _other_benchmark, generated_tasks = await _benchmark(session, 2)
    generated_task, replacement_task = generated_tasks
    source = Skill2EnvSource(
        owner_id=job.submitted_by,
        manifest_digest=generated_task.digest,
        snapshot={},
    )
    session.add(source)
    await session.flush()
    generation = Skill2EnvGeneration(
        job_id=job.job_id,
        source_id=source.source_id,
        owner_id=job.submitted_by,
        idempotency_key="hold-test",
        options={},
    )
    session.add(generation)
    await session.flush()
    session.add(
        Skill2EnvTaskOrigin(
            task_id=generated_task.task_id,
            digest=generated_task.digest,
            generation_id=generation.generation_id,
        )
    )
    await session.flush()
    assert await _held(session) == set()
    before = await _keys(session, job.job_id)
    assert f"bench:{benchmark_id}" in before

    if mutation == "insert":
        session.add(
            RunGroupTask(
                group_id=group_id,
                ordinal=1,
                task_id=generated_task.task_id,
                task_digest=generated_task.digest,
                archive_digest=generated_task.archive_digest,
            )
        )
    else:
        membership = RunGroupTask(
            group_id=group_id,
            ordinal=1,
            task_id=replacement_task.task_id,
            task_digest=replacement_task.digest,
            archive_digest=replacement_task.archive_digest,
        )
        session.add(membership)
        await session.flush()
        membership.task_id = generated_task.task_id
        membership.task_digest = generated_task.digest
        membership.archive_digest = generated_task.archive_digest
    await session.flush()

    assert await _held(session) == {job.job_id}
    assert await _keys(session, job.job_id) == set()

    await _answer_asks(session)

    after = await _keys(session, job.job_id)
    assert await _held(session) == set()
    assert f"bench:{benchmark_id}" not in after
    assert f"bench_owner:{benchmark_id}" in after


async def test_a_scored_trial_holds_nothing(session, users) -> None:
    """Scoring writes trials and run status, none of them a narrowing column, so it
    holds no run and keeps every key."""
    job, _trial, task = await _public_run(session)
    group = await session.scalar(
        sa.select(RunGroup)
        .join(RunGroupJob, RunGroupJob.group_id == RunGroup.group_id)
        .where(RunGroupJob.job_id == job.job_id)
    )
    assert group is not None
    before = await _keys(session, job.job_id)

    await _graded_trial(session, group, await session.get(Task, task.task_id))
    await session.flush()

    assert await _held(session) == set()
    assert await _keys(session, job.job_id) == before
