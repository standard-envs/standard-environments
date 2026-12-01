"""Each trial's stored keys open it to the accounts `trial_readable_to` admits."""

from uuid import UUID

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import (
    ADMIN,
    OWNER,
    STRANGER,
    _benchmark,
    _group,
    _trial,
)
from sqlalchemy.ext.asyncio import AsyncSession
from test_run_audience_keys import LIVE_ONLY, STATES, STORED, VIEWERS, _grant_state
from test_run_list_rows import NO_ASK, _columns_read, _parity_corpus

from ge_api.db.tables import (
    JobSubmission,
    RunListAsk,
    RunListRow,
    Task,
    Trial,
    TrialKey,
    User,
)
from ge_api.db.tables.jobs import ADDITIONAL_GRADING
from ge_api.services import run_list_rows as stored
from ge_api.services.score_projection import drain_queued
from ge_api.services.trial_keys import store_trial_keys, trial_keys
from ge_api.services.visibility import trial_readable_to
from ge_api.testing import drain_score_queue, worker_sessions
from ge_core.models.task import TaskVisibility

#: The viewers with a stored list: three accounts and an operator.
HOLDERS = [*STORED, "operator"]
#: A private run's frozen config, as a launch with owner-only skill evidence writes it.
PRIVATE_RUN = {"owner_only": True}


async def _admitted(session: AsyncSession, viewer: str) -> set[UUID]:
    """The trials `trial_readable_to` admits *viewer* to."""
    rule = trial_readable_to(VIEWERS[viewer])
    return set(await session.scalars(sa.select(Trial.trial_id).where(rule)))


async def _held(session: AsyncSession, viewer: str) -> list[str]:
    """*viewer*'s stored permission list."""
    stored_list = sa.select(User.permissions).where(
        User.user_id == VIEWERS[viewer].user_id
    )
    return list(await session.scalar(stored_list))


async def _calculated(session: AsyncSession) -> set[tuple[UUID, str]]:
    """Every trial key the rule gives."""
    return set((await session.execute(trial_keys())).tuples())


async def _written(session: AsyncSession) -> set[tuple[UUID, str]]:
    """Every trial key stored."""
    rows = await session.execute(sa.select(TrialKey.trial_id, TrialKey.key))
    return set(rows.tuples())


async def _opened(session: AsyncSession, viewer: str) -> set[UUID]:
    """The trials whose calculated keys hold one of *viewer*'s stored keys."""
    held = set(await _held(session, viewer))
    return {trial for trial, key in await _calculated(session) if key in held}


async def _keys_of(session: AsyncSession, trial: Trial) -> set[str]:
    """*trial*'s calculated account and audience keys, its run's share keys left out."""
    return {
        key
        for trial_id, key in await _calculated(session)
        if trial_id == trial.trial_id and key.startswith(("user:", "audience:"))
    }


async def _private_task_run(
    session: AsyncSession, **fields: object
) -> tuple[JobSubmission, Trial, Task]:
    """One graded run of a private task in the owner's benchmark, with its trial."""
    benchmark, tasks = await _benchmark(session, 1)
    tasks[0].visibility = TaskVisibility.PRIVATE
    group = await _group(session, benchmark, tasks)
    job, trial = await _trial(session, group, tasks[0], **fields)
    await session.flush()
    return job, trial, tasks[0]


async def _added_grading(
    session: AsyncSession, graded: Trial, task: Task, by: str
) -> tuple[JobSubmission, Trial]:
    """Another judge's grading of *graded*, launched by *by*, as a regrade writes it."""
    group = await _group(session, *(await _benchmark(session, 1)))
    job, trial = await _trial(session, group, task, member=False, submitted_by=by)
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job.job_id)
        .values(
            retry_of_trial_id=graded.trial_id,
            source_agent_job_id=graded.job_id,
            grading_purpose=ADDITIONAL_GRADING,
        )
    )
    return job, trial


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("viewer", HOLDERS)
async def test_a_stored_list_alone_opens_the_trials_the_rule_admits(
    session, users, viewer, state
) -> None:
    """An account's `users.permissions` match the trials the rule admits it to, less
    the trials of the runs only the live per-reader share check lends."""
    jobs, benchmark, successor = await _parity_corpus(session)
    await _grant_state(session, benchmark, successor, state)
    lent_runs = [jobs[name].job_id for name in LIVE_ONLY.get((viewer, state), ())]
    lent = set(
        await session.scalars(
            sa.select(Trial.trial_id).where(Trial.job_id.in_(lent_runs))
        )
    )

    admitted = await _admitted(session, viewer)
    opened = await _opened(session, viewer)

    assert opened <= admitted
    assert admitted - opened == lent


#: Each state reached from the shared benchmark, and a published one that then closes.
PATHS = [
    *([state] for state in STATES),
    ["published", "published, archived"],
    ["published", "published, deleting"],
]


@pytest.mark.parametrize("path", PATHS, ids=" then ".join)
async def test_the_pass_after_a_state_change_stores_the_keys_each_list_opens(
    session, users, path
) -> None:
    """The rows Zero reads follow a share, publish, withdrawal or closing at the pass
    its writes ask for: no key of the state before stays, each list opens the same."""
    jobs, benchmark, successor = await _parity_corpus(session)
    factory = worker_sessions(session)
    # A worker commit drains queued score refreshes, whose writes ask for runs too.
    await drain_score_queue(session, rebuild=False)
    await stored.drain_run_asks(factory)
    written = await _written(session)
    assert written == await _calculated(session)

    for state in path:
        await _grant_state(session, benchmark, successor, state)
        await session.flush()
        await drain_score_queue(session, rebuild=False)
        assert (await stored.drain_run_asks(factory))[1] is False
        written = await _written(session)
        assert written == await _calculated(session), state

    for viewer in HOLDERS:
        held = set(await _held(session, viewer))
        opened = {trial for trial, key in written if key in held}
        lent_runs = [jobs[name].job_id for name in LIVE_ONLY.get((viewer, state), ())]
        lent = set(
            await session.scalars(
                sa.select(Trial.trial_id).where(Trial.job_id.in_(lent_runs))
            )
        )
        admitted = await _admitted(session, viewer)
        assert opened <= admitted, viewer
        assert admitted - opened == lent, viewer


async def test_an_owner_only_trial_holds_its_submitters_key_and_no_other(
    session, users
) -> None:
    """Private evidence stays with its submitter: the operators' key and every share
    key leave the trial, and each stored list still opens what the rule admits."""
    _job, trial, _task = await _private_task_run(session)
    assert await _keys_of(session, trial) == {"audience:evidence", f"user:{OWNER}"}

    trial.owner_only = True
    await session.flush()

    keys = {key for trial_id, key in await _calculated(session)}
    assert keys == {f"user:{OWNER}"}
    for viewer in HOLDERS:
        assert await _opened(session, viewer) == await _admitted(session, viewer)


async def test_an_added_grading_is_keyed_to_the_owner_of_the_run_it_grades(
    session, users
) -> None:
    """The owner of a graded run reads another judge's grading of it, and loses it when
    that grading's job is private to the judge who launched it."""
    _job, graded, task = await _private_task_run(session)
    grading_job, grading = await _added_grading(session, graded, task, STRANGER)
    both = {"audience:evidence", f"user:{STRANGER}", f"user:{OWNER}"}
    assert await _keys_of(session, grading) == both
    for viewer in HOLDERS:
        assert await _opened(session, viewer) == await _admitted(session, viewer)

    grading_job.harbor_job_config = PRIVATE_RUN
    await session.flush()

    assert await _keys_of(session, grading) == {f"user:{STRANGER}"}
    for viewer in HOLDERS:
        assert await _opened(session, viewer) == await _admitted(session, viewer)


@pytest.mark.parametrize(
    "visibility", [TaskVisibility.PRIVATE, TaskVisibility.BENCHMARK]
)
async def test_a_trial_whose_job_is_gone_keeps_only_its_submitters_key(
    session, users, visibility
) -> None:
    """A trial outlives its job (`ON DELETE SET NULL`) and no write asks for it again:
    it holds the one key no write narrows, and the rule's other readers use REST."""
    _job, trial, task = await _private_task_run(session)
    task.visibility = visibility
    await session.execute(
        sa.update(Trial).where(Trial.trial_id == trial.trial_id).values(job_id=None)
    )

    assert {(t, k) for t, k in await _calculated(session) if t == trial.trial_id} == {
        (trial.trial_id, f"user:{OWNER}"),
    }
    assert trial.trial_id in await _admitted(session, "operator")
    for viewer in HOLDERS:
        opened = await _opened(session, viewer)
        admitted = await _admitted(session, viewer)
        # The submitter's own list still opens it; any other reader the rule admits
        # is left to REST.
        left_to_rest = set() if viewer == "benchmark owner" else {trial.trial_id}
        assert opened <= admitted
        assert admitted - opened <= left_to_rest


async def test_a_private_runs_submitter_reads_anothers_trial_of_it_by_rest_alone(
    session, users
) -> None:
    """The named narrowing: an operator who launched a private run reads a trial of it
    another account submitted through REST, and no stored key opens that trial."""
    job, trial, _task = await _private_task_run(session, submitted_by=ADMIN)
    job.harbor_job_config = PRIVATE_RUN
    trial.submitted_by = STRANGER
    await session.flush()

    assert trial.trial_id in await _admitted(session, "operator")
    assert trial.trial_id not in {t for t, _key in await _calculated(session)}
    for viewer in STORED:
        assert await _opened(session, viewer) == await _admitted(session, viewer)


async def test_a_pass_stores_the_rules_keys_for_listed_and_unlisted_runs(
    session, users
) -> None:
    """A pass takes a stored run's share keys from `run_list_keys` and calculates an
    unlisted run's, and both come out as the rule alone gives them."""
    job, graded, task = await _private_task_run(session)
    grading_job, _grading = await _added_grading(session, graded, task, STRANGER)
    await session.flush()
    # A worker commit drains queued score refreshes, whose writes ask for runs too.
    await drain_score_queue(session, rebuild=False)

    assert await stored.drain_run_asks(worker_sessions(session)) == (True, False)

    listed = set(await session.scalars(sa.select(RunListRow.job_id)))
    assert job.job_id in listed
    assert grading_job.job_id not in listed
    calculated = await _calculated(session)
    assert any(key.startswith("bench") for _trial_id, key in calculated)
    assert await _written(session) == calculated


async def test_a_pass_removes_a_key_the_rule_stops_giving_and_rewrites_no_kept_row(
    session, users
) -> None:
    """A trial made owner-only loses the operators' key at the next pass, and the key
    it keeps is the row the earlier pass wrote."""
    job, trial, _task = await _private_task_run(session)
    factory = worker_sessions(session)
    await drain_queued(factory)
    await stored.drain_run_asks(factory)
    versions = sa.text(
        "SELECT key, xmin::text, ctid::text FROM trial_keys WHERE trial_id = :trial"
    )
    before = {
        key: at
        for key, *at in await session.execute(versions, {"trial": trial.trial_id})
    }
    assert {"audience:evidence", f"user:{OWNER}"} <= set(before)

    async with factory() as writer, writer.begin():
        await writer.execute(
            sa.update(Trial)
            .where(Trial.trial_id == trial.trial_id)
            .values(owner_only=True)
        )
    await drain_queued(factory)
    await stored.drain_run_asks(factory)

    after = {
        key: at
        for key, *at in await session.execute(versions, {"trial": trial.trial_id})
    }
    assert after == {f"user:{OWNER}": before[f"user:{OWNER}"]}
    assert job.job_id not in set(await session.scalars(sa.select(RunListAsk.job_id)))


async def test_a_run_that_cannot_be_rewritten_loses_its_trials_keys_until_it_is_stored(
    session, users, monkeypatch
) -> None:
    """Zero opens a trial by its stored keys alone, so a run whose pass fails keeps no
    trial key from before the write it could not answer."""
    job, trial, _task = await _private_task_run(session)
    factory = worker_sessions(session)
    await drain_queued(factory)
    await stored.drain_run_asks(factory)
    held = await _written(session)
    assert (trial.trial_id, f"user:{OWNER}") in held
    session.add(RunListAsk(job_id=job.job_id))
    await session.flush()
    calculate = stored.calculate_runs

    async def breaks(_db, _job_ids):
        """Fail every pass."""
        raise RuntimeError("the pass broke")

    monkeypatch.setattr(stored, "calculate_runs", breaks)
    assert await stored.drain_run_asks(factory) == (True, True)
    assert await _written(session) == set()

    monkeypatch.setattr(stored, "calculate_runs", calculate)
    assert await stored.drain_run_asks(factory) == (True, False)
    assert await _written(session) == held


async def test_a_failed_pass_leaves_a_jobless_trial_only_its_submitters_key(
    session, users, monkeypatch
) -> None:
    """A trial that outlived its job is named by no job, so a pass that fails drops the
    keys it held from the failed run and leaves its submitter's key row as it was."""
    job, trial, _task = await _private_task_run(session)
    factory = worker_sessions(session)
    await drain_queued(factory)
    await stored.drain_run_asks(factory)
    own = (trial.trial_id, f"user:{OWNER}")
    assert await _written(session) > {own}
    version = sa.text(
        "SELECT xmin::text, ctid::text FROM trial_keys"
        " WHERE trial_id = :trial AND key = :key"
    )
    named = {"trial": trial.trial_id, "key": own[1]}
    before = (await session.execute(version, named)).one()
    # Losing its job asks for the run it left, through the trials trigger.
    await session.execute(
        sa.update(Trial).where(Trial.trial_id == trial.trial_id).values(job_id=None)
    )
    asked = sa.select(RunListAsk.job_id)
    assert set(await session.scalars(asked)) == {job.job_id}
    calculate = stored.calculate_runs

    async def breaks(_db, _job_ids):
        """Fail every pass."""
        raise RuntimeError("the pass broke")

    monkeypatch.setattr(stored, "calculate_runs", breaks)
    assert await stored.drain_run_asks(factory) == (True, True)
    assert await _written(session) == {own}

    monkeypatch.setattr(stored, "calculate_runs", calculate)
    assert await stored.drain_run_asks(factory) == (True, False)
    assert await _written(session) == {own}
    assert (await session.execute(version, named)).one() == before


async def test_a_pass_whose_trial_key_write_fails_commits_no_row_and_keeps_its_ask(
    session, users, monkeypatch
) -> None:
    """The run's rows and its trials' keys are one commit: a key write that fails stores
    no rewritten row, withholds the run and leaves its ask for a pass that succeeds."""
    job, trial, _task = await _private_task_run(session)
    factory = worker_sessions(session)
    await drain_queued(factory)
    await stored.drain_run_asks(factory)
    listed, asked = sa.select(RunListRow.job_id), sa.select(RunListAsk.job_id)
    assert job.job_id in set(await session.scalars(listed))
    async with factory() as writer, writer.begin():
        await writer.execute(
            sa.update(Trial)
            .where(Trial.trial_id == trial.trial_id)
            .values(owner_only=True)
        )
    await drain_queued(factory)
    store = stored.store_trial_keys

    async def breaks(_db, _job_ids=None):
        """Fail every key write."""
        raise RuntimeError("the key write broke")

    monkeypatch.setattr(stored, "store_trial_keys", breaks)
    assert await stored.drain_run_asks(factory) == (True, True)
    assert await _written(session) == set()
    assert job.job_id not in set(await session.scalars(listed))
    assert job.job_id in set(await session.scalars(asked))

    monkeypatch.setattr(stored, "store_trial_keys", store)
    assert await stored.drain_run_asks(factory) == (True, False)
    assert await _written(session) == {(trial.trial_id, f"user:{OWNER}")}
    assert job.job_id in set(await session.scalars(listed))
    assert job.job_id not in set(await session.scalars(asked))


async def test_worker_start_writes_every_trials_keys(session, users) -> None:
    """The table starts empty and a pass answers only asked runs, so worker start makes
    every trial's keys the rule's, a trial with no job to ask for included."""
    jobs, _benchmark_row, _successor = await _parity_corpus(session)
    orphan = jobs["visitor graded"].job_id
    await session.execute(
        sa.update(Trial).where(Trial.job_id == orphan).values(job_id=None)
    )
    # Worker start is its own transaction; here the fixture's asks share this one.
    await session.execute(sa.delete(RunListAsk))
    assert await _written(session) == set()

    await stored.ask_for_stale_rows(worker_sessions(session))

    calculated = await _calculated(session)
    assert len({trial for trial, _key in calculated}) > len(jobs) / 2
    assert await _written(session) == calculated


async def test_the_key_statement_reads_no_column_without_an_ask_or_a_reason(
    session, users
) -> None:
    """A table or column the trial key rule starts reading fails here until a write to
    it asks for the trial's run, which is what brings a pass to rewrite the keys."""
    await _parity_corpus(session)
    statements: list[str] = []
    connection = (await session.connection()).sync_connection

    def capture(_conn, _cursor, statement, _params, _context, _many) -> None:
        """Keep each statement the key writer sends."""
        statements.append(statement)

    sa.event.listen(connection, "before_cursor_execute", capture)
    try:
        await store_trial_keys(session)
    finally:
        sa.event.remove(connection, "before_cursor_execute", capture)

    read = _columns_read(statements)
    del read["trial_keys"]
    registry = {table: set(cols) for table, _s, cols in stored.ASK_TABLES}
    assert set(read) - set(registry) == set(NO_ASK)
    for table, columns in read.items():
        # A row keeps its key for life: an insert or delete asks for that.
        missing = columns - registry[table] - set(stored.ask_key(table))
        assert not missing, (table, sorted(missing))
