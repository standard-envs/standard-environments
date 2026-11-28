"""PR 15 holds: a narrowing write holds its runs and deletes their access keys in its
own commit, and the pass rewrites them and deletes the hold in one commit."""

import asyncio
from datetime import UTC, datetime
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_custom_benchmark_rounds_api import OWNER, STRANGER, _benchmark, _group
from test_custom_benchmark_rounds_api import _trial as _graded_trial
from test_run_audience_keys import VIEWERS, _grant_state, _origin
from test_run_list_rows import _parity_corpus, _stored
from test_run_withheld import _answer_asks, _asked, _public_run

from ge_api.db.tables import (
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupJob,
    RunGroupTask,
    RunGroupTaskRevision,
    RunListAsk,
    RunListHold,
    RunListKey,
    RunListRow,
    Skill2EnvTaskOrigin,
    Task,
    TaskShare,
    Trial,
    User,
)
from ge_api.db.tables.task_run_returns import TaskRunReturn
from ge_api.services import run_list_rows as stored
from ge_api.services.custom_benchmarks import append_owned_tasks, set_member_order
from ge_api.services.run_visibility import job_visible_to, viewer_run_keys
from ge_api.services.score_projection import drain_queued
from ge_api.services.task_deletion import remove_version
from ge_api.services.visibility import (
    _unpurged,
    public_task_trial_clause,
    trial_visible_to,
)
from ge_api.testing import worker_sessions
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.models.trial import CostMeasurementSource
from ge_core.ports.identity import Principal, Role

#: The prefixes of the keys Zero's `visibleRuns` reaches a run through: a viewer holds
#: each kind (`_viewer_run_key_plan`), and `visibleRuns` skips `cb:`.
ACCESS = ("audience:", "user:", "bench:", "bench_owner:", "live:")


def _access(keys: set[str]) -> set[str]:
    """The keys of *keys* a viewer can reach a run through."""
    return {key for key in keys if key.startswith(ACCESS)}


def _filters(keys: set[str]) -> set[str]:
    """The keys of *keys* only a filter reads (dataset, benchmark, family, agent)."""
    return keys - _access(keys)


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
    """The narrowing flush itself holds the run and deletes every access key, so no
    reader's `exists` matches it before the pass; the pass gives the narrower back."""
    job, _trial, task = await _public_run(session)
    before = await _keys(session, job.job_id)
    assert "audience:public" in before
    assert _filters(before)

    task.visibility = TaskVisibility.PRIVATE
    await session.flush()

    assert await _held(session) == {job.job_id}
    assert await _keys(session, job.job_id) == _filters(before)
    held_keys = await session.scalar(
        sa.select(RunListHold.keys).where(RunListHold.job_id == job.job_id)
    )
    assert set(held_keys) == _access(before)

    await _answer_asks(session)

    after = await _keys(session, job.job_id)
    assert await _held(session) == set()
    assert after and "audience:public" not in after
    assert f"user:{job.submitted_by}" in after


async def test_the_pass_gives_back_the_keys_of_a_held_run_whose_row_did_not_change(
    session, users
) -> None:
    """A trial turned owner-only holds the run, and back, a widening, holds nothing; it
    ends where it began, so its digest does not move, and the pass rewrites its keys."""
    job, trial, _task = await _public_run(session)
    before = await _keys(session, job.job_id)

    trial.owner_only = True
    await session.flush()
    trial.owner_only = False
    await session.flush()
    assert await _keys(session, job.job_id) == _filters(before)

    await _answer_asks(session)

    assert await _held(session) == set()
    assert await _keys(session, job.job_id) == before


async def test_a_failed_pass_leaves_the_run_held_and_the_next_pass_gives_it_back(
    session, users, monkeypatch
) -> None:
    """While its pass fails the held run stays out of every reader's view, hold and ask
    kept; the next drain, once the failure clears, rewrites it and drops the hold."""
    job, _trial, task = await _public_run(session)
    before = await _keys(session, job.job_id)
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
    assert await _keys(session, job.job_id) == _filters(before)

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
    async with factory() as check:
        before = await _keys(check, job.job_id)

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
        asks = [
            (ask_id, job_id)
            for ask_id, job_id in (
                await queue.execute(
                    sa.select(RunListAsk.ask_id, RunListAsk.job_id).where(
                        RunListAsk.job_id == job.job_id
                    )
                )
            ).all()
        ]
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
        assert await _keys(check, job.job_id) == _filters(before)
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
    await _origin(session, generated_task, approved=False)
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
    assert await _keys(session, job.job_id) == _filters(before)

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


#: One narrowing write per row of plan (i) table (b) and per event `_narrows` renders a
#: rule for, named by its table.
NARROWING_WRITES = (
    "tasks: public to private",
    "tasks: benchmark to listed",
    "tasks: version removed",
    "custom_benchmark_tasks: member removed",
    "task_run_returns: return undone",
    "trials: owner-only",
    "job_submissions: purged",
    "job_submissions: private evidence",
    "job_submissions: submitter changed",
    "job_submissions: task changed",
    "skill2env_task_origins: approval withdrawn",
    "skill2env_task_origins: unapproved origin added",
    "run_groups: owner-only",
    "run_group_jobs: run removed",
    "run_group_attempt_executions: execution removed",
    "run_group_tasks: unapproved task added",
    "run_group_tasks: task repointed to unapproved",
    "run_group_task_revisions: draft pinned",
)
#: One widening transition per writer that has one, named by its table.
WIDENING_WRITES = (
    "tasks: private to benchmark",
    "trials: owner-only lifted",
    "job_submissions: private evidence lifted",
    "skill2env_task_origins: approved",
    "run_groups: owner-only lifted",
    "run_group_tasks: approved task added",
)


async def _group_of(session, job: JobSubmission) -> RunGroup:
    """The run group that holds *job* as a member."""
    group = await session.scalar(
        sa.select(RunGroup)
        .join(RunGroupJob, RunGroupJob.group_id == RunGroup.group_id)
        .where(RunGroupJob.job_id == job.job_id)
    )
    assert group is not None
    return group


async def _add_group_task(session, group: RunGroup, task_id: UUID | None) -> None:
    """Add the task *task_id* to *group* after its last task."""
    task = await session.get(Task, task_id)
    assert task is not None
    last = await session.scalar(
        sa.select(sa.func.max(RunGroupTask.ordinal)).where(
            RunGroupTask.group_id == group.group_id
        )
    )
    session.add(
        RunGroupTask(
            group_id=group.group_id,
            ordinal=last + 1,
            task_id=task.task_id,
            task_digest=task.digest,
            archive_digest=task.archive_digest,
        )
    )


async def _narrow(session, jobs: dict, write: str) -> None:
    """Apply *write*, one of `NARROWING_WRITES`, to the parity corpus and flush."""
    graded = jobs["visitor graded"]
    task = await session.get(Task, graded.task_id)
    assert task is not None
    match write:
        case "tasks: public to private":
            task.visibility = TaskVisibility.PRIVATE
        case "tasks: benchmark to listed":
            task.visibility, task.state = TaskVisibility.LISTED, ReviewState.ACCEPTED
        case "tasks: version removed":
            listed = await session.get(Task, jobs["listed accepted"].task_id)
            assert listed is not None
            await remove_version(session, listed)
        case "custom_benchmark_tasks: member removed":
            # The grantee reads the successor through this member alone, and the walk
            # lends runs past a version change only to a reader of the successor.
            owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
            group = await _group_of(session, jobs["launched"])
            successor = await session.get(Task, jobs["changed version"].task_id)
            assert group.custom_benchmark_id is not None and successor is not None
            await append_owned_tasks(
                session,
                owner,
                group.custom_benchmark_id,
                [(successor.task_id, successor.digest)],
            )
            await session.execute(
                sa.delete(TaskShare).where(
                    TaskShare.task_id == successor.task_id,
                    TaskShare.user_id == STRANGER,
                )
            )
            await session.flush()
            await set_member_order(
                session, owner, group.custom_benchmark_id, [], [successor.task_id]
            )
        case "task_run_returns: return undone":
            await session.execute(
                sa.delete(TaskRunReturn).where(
                    TaskRunReturn.fork_task_id == jobs["returned fork"].task_id
                )
            )
        case "trials: owner-only":
            await session.execute(
                sa.update(Trial)
                .where(Trial.job_id == graded.job_id)
                .values(owner_only=True)
            )
        case "job_submissions: purged":
            graded.purged_at = datetime.now(UTC)
        case "job_submissions: private evidence":
            graded.harbor_job_config = {"owner_only": True}
        case "job_submissions: submitter changed":
            jobs["grantee's own"].submitted_by = OWNER
        case "job_submissions: task changed":
            graded.task_id = jobs["accepted, not listed"].task_id
        case "skill2env_task_origins: approval withdrawn":
            # No deployed writer withdraws approval, so this write also sets the guard's
            # "unapproved" mark, on a private task in a shared group.
            other = await session.get(Task, jobs["legacy exact trial"].task_id)
            assert other is not None
            await _origin(session, other, approved=True)
            await session.execute(
                sa.update(Skill2EnvTaskOrigin)
                .where(Skill2EnvTaskOrigin.task_id == other.task_id)
                .values(security_approved_at=None)
            )
            await session.execute(
                sa.update(Task)
                .where(Task.task_id == other.task_id)
                .values(generated_origin="unapproved")
            )
        case "skill2env_task_origins: unapproved origin added":
            await _origin(session, task, approved=False)
        case "run_groups: owner-only":
            (await _group_of(session, jobs["launched"])).owner_only = True
        case "run_group_jobs: run removed":
            # Not "launched": its slot's execution row keeps it in the group.
            await session.execute(
                sa.delete(RunGroupJob).where(
                    RunGroupJob.job_id == jobs["reader's group run"].job_id
                )
            )
        case "run_group_attempt_executions: execution removed":
            # The slot's last attempt; an earlier one is a later one's RESTRICT lineage.
            await session.execute(
                sa.delete(RunGroupAttemptExecution).where(
                    RunGroupAttemptExecution.job_id == jobs["replacement"].job_id
                )
            )
        case "run_group_tasks: unapproved task added":
            group = await _group_of(session, jobs["launched"])
            await _add_group_task(session, group, jobs["generated"].task_id)
        case "run_group_tasks: task repointed to unapproved":
            # A fresh row: one a group run names cannot change task (its FK has no
            # ON UPDATE), and adding the approved task first holds nothing.
            group = await _group_of(session, jobs["launched"])
            approved_id = jobs["approved generated"].task_id
            await _add_group_task(session, group, approved_id)
            await session.flush()
            generated = await session.get(Task, jobs["generated"].task_id)
            assert generated is not None
            await session.execute(
                sa.update(RunGroupTask)
                .where(
                    RunGroupTask.group_id == group.group_id,
                    RunGroupTask.task_id == approved_id,
                )
                .values(
                    task_id=generated.task_id,
                    task_digest=generated.digest,
                    archive_digest=generated.archive_digest,
                )
            )
        case "run_group_task_revisions: draft pinned":
            # A task has at most one draft: pin the revision the corpus's slot ran.
            slot = await session.scalar(
                sa.select(RunGroupTaskRevision).where(
                    RunGroupTaskRevision.task_id == jobs["launched"].task_id
                )
            )
            assert slot is not None
            session.add(
                RunGroupTaskRevision(
                    group_id=(await _group_of(session, jobs["launched"])).group_id,
                    task_id=slot.task_id,
                    draft_id=slot.draft_id,
                    revision_id=slot.revision_id,
                    revision_digest=slot.revision_digest,
                    manifest_digest=slot.manifest_digest,
                )
            )
        case _:
            raise AssertionError(write)
    await session.flush()


async def _widen(session, jobs: dict, write: str) -> None:
    """Apply *write*, one of `WIDENING_WRITES`, to the parity corpus and flush."""
    match write:
        case "tasks: private to benchmark":
            task = await session.get(Task, jobs["accepted, not listed"].task_id)
            assert task is not None
            task.visibility = TaskVisibility.BENCHMARK
        case "trials: owner-only lifted":
            await session.execute(
                sa.update(Trial)
                .where(Trial.job_id == jobs["owner-only trial"].job_id)
                .values(owner_only=False)
            )
        case "job_submissions: private evidence lifted":
            jobs["owner-only evidence"].harbor_job_config = {}
        case "skill2env_task_origins: approved":
            await session.execute(
                sa.update(Skill2EnvTaskOrigin)
                .where(Skill2EnvTaskOrigin.task_id == jobs["generated"].task_id)
                .values(security_approved_at=datetime.now(UTC))
            )
        case "run_groups: owner-only lifted":
            (await _group_of(session, jobs["owner-only group run"])).owner_only = False
        case "run_group_tasks: approved task added":
            group = await _group_of(session, jobs["launched"])
            await _add_group_task(session, group, jobs["approved generated"].task_id)
        case _:
            raise AssertionError(write)
    await session.flush()


async def _zero_keys(session, principal: Principal | None) -> set[str]:
    """The keys Zero's `visibleRuns` matches *principal*'s runs through: its viewer
    keys but `cb:`, with a `live:` key for each run `live_shared_runs` lends it."""
    return {
        key
        for key in await viewer_run_keys(session, principal)
        if not key.startswith("cb:")
    }


def _read_trials(principal: Principal | None) -> sa.ColumnElement[bool]:
    """The trials *principal* reads live; a visitor reads a public task's, unpurged."""
    if principal is None:
        return sa.and_(_unpurged(), public_task_trial_clause())
    return trial_visible_to(principal)


@pytest.mark.parametrize("write", NARROWING_WRITES)
async def test_until_the_pass_zero_shows_each_viewer_only_what_it_reads_live(
    session, users, write
) -> None:
    """After a narrowing flush and before any pass, the keys a viewer held before or
    after it reach only runs it reads live, and their rows only trials it reads."""
    jobs, benchmark, successor = await _parity_corpus(session)
    await _grant_state(session, benchmark, successor, "successor readable")
    await _stored(session)
    assert await _asked(session) == set()
    before = {
        viewer: await _zero_keys(session, principal)
        for viewer, principal in VIEWERS.items()
    }

    await _narrow(session, jobs, write)

    assert await _asked(session)
    names = {job.job_id: name for name, job in jobs.items()}
    for viewer, principal in VIEWERS.items():
        keys = before[viewer] | await _zero_keys(session, principal)
        shown = set(
            await session.scalars(
                sa.select(RunListKey.job_id).where(RunListKey.key.in_(keys))
            )
        )
        live = set(
            await session.scalars(
                sa.select(JobSubmission.job_id).where(job_visible_to(principal))
            )
        )
        assert shown <= live, (
            viewer,
            sorted(names.get(j, str(j)) for j in shown - live),
        )
        read = {
            str(trial_id)
            for trial_id in await session.scalars(
                sa.select(Trial.trial_id).where(
                    Trial.job_id.in_(shown), _read_trials(principal)
                )
            )
        }
        rows = await session.execute(
            sa.select(RunListRow.job_id, RunListRow.row).where(
                RunListRow.job_id.in_(shown)
            )
        )
        for job_id, row in rows:
            assert set(row["trial_rewards"]) <= read, (viewer, names.get(job_id))


@pytest.mark.parametrize("write", WIDENING_WRITES)
async def test_a_widening_write_asks_for_its_runs_and_holds_or_deletes_nothing(
    session, users, write
) -> None:
    """A write that narrows no reader still asks for its runs, but holds none and
    deletes no stored key, so Zero copies no key row for it."""
    jobs, _benchmark, _successor = await _parity_corpus(session)
    await _stored(session)
    assert await _asked(session) == set()
    stored_keys = sa.select(RunListKey.job_id, RunListKey.key)
    before = set((await session.execute(stored_keys)).tuples())

    await _widen(session, jobs, write)

    assert await _asked(session)
    assert await _held(session) == set()
    assert before <= set((await session.execute(stored_keys)).tuples())
