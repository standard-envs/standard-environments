"""A change spanning several families commits with its rows queued and asks for one
drain, and the drain writes the scores the commit would have written."""

import asyncio
from contextlib import suppress
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import sqlalchemy as sa
from benchmark_sharing_authoring_locks_support import _wait_locked
from custom_benchmark_rounds_api_support import (
    ADMIN,
    OWNER,
    _benchmark,
    _digest,
    _group,
    _trial,
)
from drain_timing_support import _drain_lines, _fields
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import (
    CustomBenchmark,
    JobSubmission,
    ScoreRefreshQueue,
    Task,
    TrialOutcome,
    User,
)
from ge_api.services import score_projection
from ge_api.services.score_drain import request_score_drain, set_score_drain_starter
from ge_api.services.score_projection import (
    drain_queued,
    project_queued,
    projection_differences,
    queue_waits,
)
from ge_api.testing import HANG_GUARD_S
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Role


@pytest.fixture
async def world(isolated_engine):
    """Committed users, two public task families on one benchmark, and their group."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR, display_name="Owner"))
        seed.add(User(user_id=ADMIN, role=Role.ADMIN, display_name="Admin"))
        await seed.flush()
        benchmark, tasks = await _benchmark(seed, 2)
        for task in tasks:
            task.visibility = TaskVisibility.BENCHMARK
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
    """The drain commits each public family and a fresh projection finds no drift."""
    # Review finding shown invalid: the savepoint fixture shares the writer's
    # transaction ID, so its commit hook sees the remaining family after marks.
    # The worker commits each family separately, and the no-starter test covers
    # projection of both families in the writer's commit.
    factory, tasks, group = world
    assert all(task.visibility.is_public for task in tasks)
    runs = await _write_both(factory, tasks, group)

    assert await drain_queued(factory) == 2

    stored = await _outcomes(factory, runs)
    assert sorted(row.score_reward for row in stored) == [0.3, 0.6]
    assert await _queue(factory) == []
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
            name=f"published-{uuid4().hex}",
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


async def test_a_benchmark_publish_leaves_its_member_families_for_one_drain(
    world, asks
):
    """A publish only adds readers, so its commit asks for one drain instead of
    projecting every member's family in its own commit (363 for RandomBench)."""
    factory, tasks, group = world
    async with factory() as writer:
        benchmark = await writer.get(CustomBenchmark, group.custom_benchmark_id)
        benchmark.visibility = "public"
        benchmark.published_at = datetime.now(UTC)
        benchmark.published_by = ADMIN
        await writer.commit()
    await asyncio.sleep(0)

    queued = await _queue(factory)
    assert {(row.task_org, row.task_name) for row in queued} == {
        (task.org, task.name) for task in tasks
    }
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


async def _queued_rows(factory):
    """The queue rows as a drain reads them."""
    async with factory() as reader:
        return (await reader.execute(sa.select(*score_projection.QUEUE_COLUMNS))).all()


async def test_a_family_a_projector_holds_is_left_to_the_projection(world, asks):
    """The skip takes each family's projection lock without waiting, so a family whose
    lock another transaction holds keeps its row and the other families are dropped."""
    factory, _tasks, _group_row = world
    added = _new_tasks(3)
    async with factory() as writer:
        writer.add_all(added)
        await writer.commit()
    await asyncio.sleep(0)
    held = added[0]
    async with factory() as holder, holder.begin():
        await holder.execute(
            sa.select(
                sa.func.pg_advisory_xact_lock(
                    sa.func.hashtext(f"score:{held.org}/{held.name}")
                )
            )
        )
        async with factory() as skipper:
            rows = await _queued_rows(factory)
            left = await score_projection.skip_unscored(skipper, rows)
            await skipper.commit()

    assert {(row.task_org, row.task_name) for row in left} == {(held.org, held.name)}
    assert [(row.task_org, row.task_name) for row in await _queued_rows(factory)] == [
        (held.org, held.name)
    ]


async def test_a_trial_landing_before_the_lock_keeps_its_family(
    world, asks, monkeypatch, caplog
):
    """The no-data check runs again under the lock, so a family that gains a trial
    after the first read is projected, not dropped."""
    factory, _tasks, group = world
    added, other = _new_tasks(2)
    async with factory() as writer:
        writer.add_all([added, other])
        await writer.commit()
    await asyncio.sleep(0)
    rows = await _queued_rows(factory)
    first = score_projection.unscored_families
    calls: list[int] = []

    async def trial_lands_after_the_first_read(session, queued):
        """Answer as usual, then commit a trial into the family once."""
        found = await first(session, queued)
        calls.append(1)
        if len(calls) == 1:
            async with factory() as writer:
                await _trial(writer, group, added, reward=0.5, member=False)
                await writer.commit()
        return found

    monkeypatch.setattr(
        score_projection, "unscored_families", trial_lands_after_the_first_read
    )
    async with factory() as skipper:
        left = await score_projection.skip_unscored(skipper, rows)
        await skipper.commit()

    assert "score skip failed" not in caplog.text
    assert [(row.task_org, row.task_name) for row in left] == [(added.org, added.name)]


async def test_the_sweep_locks_and_commits_a_chunk_of_families_at_a_time(
    world, asks, monkeypatch
):
    """Five unscored families with a chunk of two take three commits, each holding at
    most two advisory locks, and every row is dequeued."""
    factory, _tasks, _group_row = world
    async with factory() as writer:
        writer.add_all(_new_tasks(5))
        await writer.commit()
    await asyncio.sleep(0)
    monkeypatch.setattr(score_projection, "SWEEP_FAMILIES", 2)
    sizes: list[int] = []
    skip = score_projection.skip_unscored

    async def counted(session, queued):
        """Note how many families each sweep chunk holds."""
        sizes.append(len({(row.task_org, row.task_name) for row in queued}))
        return await skip(session, queued)

    monkeypatch.setattr(score_projection, "skip_unscored", counted)

    await drain_queued(factory)

    assert sizes == [2, 2, 1] and await _queue(factory) == []


def _spy_projection(monkeypatch):
    """Wrap `project_family`: log each call's family and jobs, and hold the first open
    until released; returns the log and its two events."""
    real = score_projection.project_family
    calls: list[tuple[str, set | None]] = []
    inside, release = asyncio.Event(), asyncio.Event()

    async def spy(session, org, name, jobs):
        """Log the call, hold the first one inside its projection, then project."""
        calls.append((name, None if jobs is None else set(jobs)))
        if len(calls) == 1:
            inside.set()
            await release.wait()
        return await real(session, org, name, jobs)

    monkeypatch.setattr(score_projection, "project_family", spy)
    return calls, inside, release


async def _drain_family(factory, task, pid=None):
    """Drain one family as `_project_families` does, reading its rows and then draining
    them; *pid* gets this transaction's backend pid before the read."""
    async with factory() as session, session.begin():
        if pid is not None:
            pid.set_result(await session.scalar(sa.text("SELECT pg_backend_pid()")))
        queued = (
            await session.execute(
                sa.select(*score_projection.QUEUE_COLUMNS).where(
                    ScoreRefreshQueue.task_org == task.org,
                    ScoreRefreshQueue.task_name == task.name,
                )
            )
        ).all()
        return await score_projection.drain(session, queued)


async def _stop_drains(release, *drains):
    """Release the held drain, then cancel any drain a failed test left running."""
    release.set()
    for drain in drains:
        if drain is not None and not drain.done():
            drain.cancel()
            with suppress(asyncio.CancelledError):
                await drain


async def test_a_second_drain_over_a_projected_family_does_not_project_it_again(
    world, asks, monkeypatch, caplog
):
    """A drain that waited on the family lock finds the first drain's rows gone: the
    family projects once and the second drain's line reports families=0."""
    factory, tasks, group = world
    runs = await _write_both(factory, tasks, group)
    calls, inside, release = _spy_projection(monkeypatch)
    pid = asyncio.get_running_loop().create_future()
    caplog.clear()

    first = asyncio.create_task(_drain_family(factory, tasks[0]))
    second = None
    try:
        await asyncio.wait_for(inside.wait(), HANG_GUARD_S)
        second = asyncio.create_task(_drain_family(factory, tasks[0], pid))
        async with factory() as observer:
            backend = await asyncio.wait_for(pid, HANG_GUARD_S)
            await _wait_locked(observer, backend, second)
        release.set()
        results = await asyncio.wait_for(asyncio.gather(first, second), HANG_GUARD_S)
    finally:
        await _stop_drains(release, first, second)

    assert results == [0, 0]
    assert [name for name, _ in calls] == [tasks[0].name]
    assert {row.task_name for row in await _queue(factory)} == {tasks[1].name}
    assert len(await _outcomes(factory, runs[:1])) == 1
    families = [_fields(line)["families"] for line in _drain_lines(caplog)]
    assert sorted(families) == [0, 1]


async def test_a_second_drain_still_projects_a_row_the_first_never_read(
    world, asks, monkeypatch
):
    """The re-read drops only the rows already projected, so a row queued while the
    first drain ran still projects."""
    factory, tasks, group = world
    earlier = await _write_both(factory, tasks, group)
    calls, inside, release = _spy_projection(monkeypatch)
    pid = asyncio.get_running_loop().create_future()

    first = asyncio.create_task(_drain_family(factory, tasks[0]))
    second = None
    try:
        await asyncio.wait_for(inside.wait(), HANG_GUARD_S)
        later = await asyncio.wait_for(_write_both(factory, tasks, group), HANG_GUARD_S)
        second = asyncio.create_task(_drain_family(factory, tasks[0], pid))
        async with factory() as observer:
            backend = await asyncio.wait_for(pid, HANG_GUARD_S)
            await _wait_locked(observer, backend, second)
        release.set()
        results = await asyncio.wait_for(asyncio.gather(first, second), HANG_GUARD_S)
    finally:
        await _stop_drains(release, first, second)

    assert results == [0, 0]
    assert calls == [
        (tasks[0].name, {earlier[0][0].job_id}),
        (tasks[0].name, {later[0][0].job_id}),
    ]
    assert len(await _outcomes(factory, [earlier[0], later[0]])) == 2
    assert {row.task_name for row in await _queue(factory)} == {tasks[1].name}


async def test_a_row_queued_while_a_drain_waits_stays_for_the_next_drain(
    world, asks, monkeypatch
):
    """A row committed after the waiting drain read its rows stays queued through both
    drains and the next drain projects it."""
    factory, tasks, group = world
    earlier = await _write_both(factory, tasks, group)
    calls, inside, release = _spy_projection(monkeypatch)
    pid = asyncio.get_running_loop().create_future()

    first = asyncio.create_task(_drain_family(factory, tasks[0]))
    second = None
    try:
        await asyncio.wait_for(inside.wait(), HANG_GUARD_S)
        second = asyncio.create_task(_drain_family(factory, tasks[0], pid))
        async with factory() as observer:
            backend = await asyncio.wait_for(pid, HANG_GUARD_S)
            await _wait_locked(observer, backend, second)
        later = await asyncio.wait_for(_write_both(factory, tasks, group), HANG_GUARD_S)
        release.set()
        results = await asyncio.wait_for(asyncio.gather(first, second), HANG_GUARD_S)
    finally:
        await _stop_drains(release, first, second)

    assert results == [0, 0]
    kept = {
        row.job_id for row in await _queue(factory) if row.task_name == tasks[0].name
    }
    assert later[0][0].job_id in kept and earlier[0][0].job_id not in kept
    assert calls == [(tasks[0].name, {earlier[0][0].job_id})]

    # Review finding answered (2026-11-27): the line-556 witness drives this same
    # wrapper to TimeoutError; a stall here retests asyncio.wait_for, not this test.
    assert await asyncio.wait_for(_drain_family(factory, tasks[0]), HANG_GUARD_S) == 0
    assert calls[1:] == [(tasks[0].name, {later[0][0].job_id})]
    assert len(await _outcomes(factory, [earlier[0], later[0]])) == 2
    assert tasks[0].name not in {row.task_name for row in await _queue(factory)}
