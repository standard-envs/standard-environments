"""PR 15 holds: a narrowing write holds its runs and deletes their keys in its own
commit, and the pass rewrites them and deletes the hold in one commit."""

from uuid import UUID

import sqlalchemy as sa
from test_custom_benchmark_rounds_api import _trial as _graded_trial
from test_run_withheld import _answer_asks, _asked, _public_run

from ge_api.db.tables import RunGroup, RunGroupJob, RunListHold, RunListKey, Task
from ge_api.services import run_list_rows as stored
from ge_api.testing import worker_sessions
from ge_core.models.task import TaskVisibility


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
