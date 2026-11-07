"""A change spanning several families commits with its rows queued and asks for one
drain, and the drain writes the scores the commit would have written."""

import asyncio
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_custom_benchmark_rounds_api import OWNER, _benchmark, _digest, _group, _trial

from ge_api.db.tables import JobSubmission, ScoreRefreshQueue, Task, TrialOutcome, User
from ge_api.services import score_projection
from ge_api.services.score_drain import request_score_drain, set_score_drain_starter
from ge_api.services.score_projection import (
    drain_queued,
    project_queued,
    projection_differences,
    queue_waits,
)
from ge_core.ports.identity import Role


@pytest.fixture
async def world(isolated_engine):
    """Committed users, a two-task benchmark and its group, with nothing queued."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        benchmark, tasks = await _benchmark(seed, 2)
        group = await _group(seed, benchmark, tasks)
        await seed.commit()
    return factory, tasks, group


@pytest.fixture
async def asks():
    """Count drain starts; naming a starter is what lets a commit leave rows queued."""
    started: list[int] = []

    async def start() -> None:
        """Record one start."""
        started.append(1)

    set_score_drain_starter(start)
    yield started
    set_score_drain_starter(None)


async def _write_both(factory, tasks, group):
    """One transaction writing a graded run in each of the two families."""
    async with factory() as writer:
        first = await _trial(writer, group, tasks[0], reward=0.3)
        second = await _trial(writer, group, tasks[1], reward=0.6)
        await writer.commit()
    await asyncio.sleep(0)
    return first, second


async def _outcomes(factory, runs):
    """The stored outcome rows of these (job, trial) pairs."""
    async with factory() as check:
        return (
            await check.scalars(
                sa.select(TrialOutcome).where(
                    TrialOutcome.trial_id.in_([trial.trial_id for _, trial in runs])
                )
            )
        ).all()


async def _queue(factory):
    """Every row left in the score queue."""
    async with factory() as check:
        return (await check.scalars(sa.select(ScoreRefreshQueue))).all()


async def test_a_change_to_several_families_leaves_its_rows_for_one_drain(world, asks):
    """The commit writes no score, keeps its queue rows and asks for one drain."""
    factory, tasks, group = world

    runs = await _write_both(factory, tasks, group)

    assert await _outcomes(factory, runs) == []
    assert await queue_waits(factory)
    assert asks == [1]


async def test_the_drain_writes_the_scores_the_commit_would_have(world, asks):
    """Every family projects one per commit, and a fresh projection finds no drift."""
    factory, tasks, group = world
    runs = await _write_both(factory, tasks, group)

    assert await drain_queued(factory) == 2

    stored = await _outcomes(factory, runs)
    assert sorted(row.score_reward for row in stored) == [0.3, 0.6]
    assert not await queue_waits(factory)
    async with factory() as check:
        differences, skipped = await projection_differences(
            check, [(task.org, task.name) for task in tasks]
        )
    assert differences == [] and skipped == 0


async def test_a_change_to_one_family_still_projects_in_its_commit(world, asks):
    """A single family's score lands with its write, as every grade does."""
    factory, tasks, group = world
    async with factory() as writer:
        run = await _trial(writer, group, tasks[0], reward=0.4)
        await writer.commit()

    stored = await _outcomes(factory, [run])
    assert [row.score_reward for row in stored] == [0.4]
    assert await _queue(factory) == [] and asks == []


async def test_a_process_with_no_drain_projects_every_family_in_its_commit(world):
    """A migration or script has no starter, so nothing waits for a drain it lacks."""
    factory, tasks, group = world

    runs = await _write_both(factory, tasks, group)

    assert len(await _outcomes(factory, runs)) == 2
    assert await _queue(factory) == []


async def test_a_removal_across_families_projects_in_its_commit(world, asks):
    """A purge hides results, so it never waits for the drain."""
    factory, tasks, group = world
    runs = await _write_both(factory, tasks, group)
    await drain_queued(factory)
    asks.clear()

    async with factory() as writer:
        await writer.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id.in_([job.job_id for job, _ in runs]))
            .values(purged_at=sa.func.now())
        )
        await writer.commit()

    assert await _queue(factory) == [] and asks == []
    assert not any(row.eligible for row in await _outcomes(factory, runs))


def _new_tasks(count: int) -> list[Task]:
    """Task rows in families of their own, as a dataset publish adds them."""
    return [
        Task(
            org=OWNER,
            name=f"published-{uuid4().hex[:8]}",
            version=1,
            digest=_digest(f"task-{uuid4()}"),
            archive_digest=_digest(f"archive-{uuid4()}"),
            contributor_id=OWNER,
            title=f"Published {index}",
        )
        for index in range(count)
    ]


async def test_new_tasks_across_families_leave_their_rows_for_one_drain(world, asks):
    """A publish only adds task rows, so its commit asks for one drain instead of
    projecting every family it touched (10,626 of them on 2026-11-06)."""
    factory, _tasks, _group_row = world
    async with factory() as writer:
        writer.add_all(_new_tasks(2))
        await writer.commit()
    await asyncio.sleep(0)

    queued = await _queue(factory)
    assert len(queued) == 2 and all(row.job_id is None for row in queued)
    assert asks == [1]


async def test_the_drain_drops_new_unscored_families_in_one_pass(
    world, asks, monkeypatch
):
    """A publish's new families hold no trial, so the drain dequeues them together
    and opens no per-family projection for any of them."""
    factory, _tasks, _group_row = world
    async with factory() as writer:
        writer.add_all(_new_tasks(5))
        await writer.commit()
    await asyncio.sleep(0)
    calls: list[int] = []
    per_family = score_projection.drain

    async def counted(session, queued):
        """Count each per-family drain the sweep opens."""
        calls.append(len(queued))
        return await per_family(session, queued)

    monkeypatch.setattr(score_projection, "drain", counted)

    await drain_queued(factory)

    assert calls == [] and await _queue(factory) == []


async def test_a_failed_skip_keeps_the_commit_that_queued_it(world, monkeypatch):
    """A board mark that fails while skipping a new family never undoes the task write;
    the family's row is left marked failed, as a failed projection leaves it."""
    from ge_api.services import analyze_stats

    factory, _tasks, _group_row = world

    async def timed_out(*_args, **_kwargs):
        """Fail as a board row's lock timeout would."""
        raise RuntimeError("lock timeout")

    monkeypatch.setattr(analyze_stats, "mark_family_boards", timed_out)
    (added,) = _new_tasks(1)
    async with factory() as writer:
        writer.add(added)
        await writer.commit()

    async with factory() as check:
        assert await check.get(Task, added.task_id) is not None
    assert [row.failed_at is not None for row in await _queue(factory)] == [True]


async def test_a_task_removal_across_families_projects_in_its_commit(world, asks):
    """Deleting task rows may hide results, so it never waits for the drain."""
    factory, _tasks, _group_row = world
    added = _new_tasks(2)
    async with factory() as writer:
        writer.add_all(added)
        await writer.commit()
    await drain_queued(factory)
    asks.clear()

    async with factory() as writer:
        await writer.execute(
            sa.delete(Task).where(Task.task_id.in_([task.task_id for task in added]))
        )
        await writer.commit()

    assert await _queue(factory) == [] and asks == []


async def test_a_rolled_back_transaction_asks_for_nothing(world, asks):
    """An ask made before a rollback does not survive into the session's next commit."""
    factory, _tasks, _group_row = world
    async with factory() as writer:
        await writer.execute(sa.select(1))
        request_score_drain(writer)
        await writer.rollback()
        await writer.execute(sa.select(1))
        await writer.commit()
    await asyncio.sleep(0)

    assert asks == []


async def test_a_failed_family_keeps_its_row_and_ends_the_drain(
    world, asks, monkeypatch
):
    """The drain marks the family stale and stops asking; the next start retries it."""
    factory, tasks, group = world
    runs = await _write_both(factory, tasks, group)
    real = score_projection.project_family

    async def fails_once(session, org, name, jobs):
        """Refuse the first family and project the other, returning its projection."""
        if name == tasks[0].name:
            raise RuntimeError("projection refused")
        return await real(session, org, name, jobs)

    monkeypatch.setattr(score_projection, "project_family", fails_once)

    assert await drain_queued(factory) == 1
    rows = await _queue(factory)
    assert {row.task_name for row in rows} == {tasks[0].name}
    assert all(row.failed_at is not None for row in rows)
    assert not await queue_waits(factory)
    assert await drain_queued(factory) == 0

    monkeypatch.setattr(score_projection, "project_family", real)
    assert await project_queued(factory) == 1
    assert await _queue(factory) == []
    assert len(await _outcomes(factory, runs)) == 2
