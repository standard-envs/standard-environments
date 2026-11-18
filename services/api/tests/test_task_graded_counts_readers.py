"""The run and trial counts each reader gets for one benchmark's members, by hand."""

from __future__ import annotations

import logging
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from test_custom_benchmark_rounds_api import _group
from test_run_audience_keys import STATES, VIEWERS, _grant_state
from test_run_list_rows import _asked, _parity_corpus, _stored
from test_runs_surface import (
    ADMIN,
    MEMBER,
    NOW,
    RUNNER,
    STRANGER,
    _custom_benchmark,
    _digest,
    _graded,
    _task,
    _trial,
)
from test_task_catalog_search import _catalog

from ge_api.db.tables import (
    Job,
    JobSubmission,
    RunGroupJob,
    RunListAsk,
    RunListRow,
    Task,
    Trial,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare, CustomBenchmarkTask
from ge_api.db.tables.jobs import ADDITIONAL_GRADING
from ge_api.services import (
    custom_benchmarks,
    dataset_reads,
    run_list_reads,
    run_visibility,
    task_catalog_search,
)
from ge_api.services import run_list_rows as stored
from ge_api.services.run_list_reads import graded_counts
from ge_api.services.run_visibility import task_graded_counts
from ge_api.services.runs import RunFilters, graded_run_conditions
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

#: (runs, trials) per family for the benchmark's owner, a share grantee, a stranger
#: and an operator, who reads no other user's owner-only trial.
EXPECTED = {
    "plain": {RUNNER: (1, 2), MEMBER: (1, 2), STRANGER: (1, 2), ADMIN: (1, 2)},
    "hidden-trial": {RUNNER: (1, 2), MEMBER: (1, 1), STRANGER: (1, 1), ADMIN: (1, 1)},
    "uncounted-trial": {
        RUNNER: (1, 1),
        MEMBER: (1, 1),
        STRANGER: (1, 1),
        ADMIN: (1, 1),
    },
    "retried": {RUNNER: (1, 1), MEMBER: (1, 1), STRANGER: (1, 1), ADMIN: (1, 1)},
    "purged": {RUNNER: (1, 1), MEMBER: (1, 1), STRANGER: (1, 1), ADMIN: (1, 1)},
    "only-purged": {RUNNER: (0, 0), MEMBER: (0, 0), STRANGER: (0, 0), ADMIN: (0, 0)},
    "private-group": {RUNNER: (1, 1), MEMBER: (1, 1), STRANGER: (0, 0), ADMIN: (1, 1)},
    "private-solo": {RUNNER: (1, 1), MEMBER: (0, 0), STRANGER: (0, 0), ADMIN: (1, 1)},
    "unreachable": {RUNNER: (0, 0), MEMBER: (0, 0), STRANGER: (0, 0), ADMIN: (0, 0)},
}


#: What each of the first three families' second trial carries.
_SECOND: dict[str, dict[str, object]] = {
    "plain": {},
    "hidden-trial": {"owner_only": True},
    "uncounted-trial": {"exception_type": "AgentTimeoutError"},
}


async def _second_trial(
    session: AsyncSession, job: JobSubmission, task: Task, **fields: object
) -> None:
    """Add a finished, host-attested trial to *job*, with *fields* set on it."""
    trial = await _trial(
        session, job=job, task=task, submitted_by=RUNNER, rewards={"reward": 0.4}
    )
    trial.finished_at = NOW
    trial.harbor_payload = {"_ge_evidence_authority": "host_attested"}
    for name, value in fields.items():
        setattr(trial, name, value)
    stats = await session.get(Job, job.job_id)
    assert stats is not None
    stats.n_total_trials = stats.n_completed_trials = 2
    await session.flush()


async def _family(
    session: AsyncSession, name: str, visibility: TaskVisibility
) -> tuple[Task, JobSubmission]:
    """A task of one family and a succeeded run of it with one counted trial."""
    task = await _task(
        session,
        name=name,
        visibility=visibility,
        provenance=TaskProvenance.BENCHMARK_REFERENCE
        if visibility == TaskVisibility.BENCHMARK
        else TaskProvenance.CONTRIBUTED,
    )
    return task, await _graded(session, task, by=RUNNER)


@pytest.fixture
async def members(session: AsyncSession, users) -> list[Task]:
    """One benchmark of the families in `EXPECTED`, each built to split its readers."""
    tasks: dict[str, Task] = {}
    public = TaskVisibility.BENCHMARK
    for name in ("plain", "hidden-trial", "uncounted-trial"):
        tasks[name], job = await _family(session, name, public)
        await _second_trial(session, job, tasks[name], **_SECOND[name])
    tasks["retried"], original = await _family(session, "retried", public)
    first = await session.scalar(
        sa.select(Trial).where(Trial.job_id == original.job_id)
    )
    assert first is not None
    retry = await _graded(session, tasks["retried"], by=RUNNER)
    retry.retry_of_trial_id = first.trial_id
    tasks["purged"], purged = await _family(session, "purged", public)
    purged.purged_at = NOW
    await _graded(session, tasks["purged"], by=RUNNER)
    tasks["only-purged"], only = await _family(session, "only-purged", public)
    only.purged_at = NOW
    tasks["private-group"], grouped = await _family(
        session, "private-group", TaskVisibility.PRIVATE
    )
    tasks["private-solo"], _ = await _family(
        session, "private-solo", TaskVisibility.PRIVATE
    )
    tasks["unreachable"], nobody = await _family(
        session, "unreachable", TaskVisibility.PRIVATE
    )
    nobody.submitted_by = None
    nobody.harbor_job_config = {"owner_only": True}
    benchmark = await _custom_benchmark(session, RUNNER, *tasks.values())
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id, user_id=MEMBER, granted_by=RUNNER
        )
    )
    tasks["private-group"].archive_digest = _digest("private-group-archive")
    group = await _group(
        session, benchmark, [tasks["private-group"]], submitted_by=RUNNER
    )
    session.add(
        RunGroupJob(
            group_id=group.group_id,
            task_id=tasks["private-group"].task_id,
            job_id=grouped.job_id,
        )
    )
    await session.flush()
    return list(tasks.values())


def _as(reader: str) -> Principal:
    """The principal named *reader*: the operator for ADMIN, a contributor otherwise."""
    role = Role.ADMIN if reader == ADMIN else Role.CONTRIBUTOR
    return Principal(user_id=reader, role=role)


@pytest.mark.parametrize("reader", [RUNNER, MEMBER, STRANGER, ADMIN])
async def test_each_reader_counts_the_runs_and_trials_they_can_read(
    session: AsyncSession, members: list[Task], reader: str
) -> None:
    """Every family's run and trial counts are the hand-written ones for this reader."""
    counts = await task_graded_counts(session, _as(reader), members)
    assert {
        task.name: counts.get((task.org, task.name), (0, 0)) for task in members
    } == {name: expected[reader] for name, expected in EXPECTED.items()}


#: What a visitor reads: the stranger's column, since no grant reaches either.
VISITOR = {name: cells[STRANGER] for name, cells in EXPECTED.items()}
READS_LOG = "ge_api.services.run_list_reads"
#: The one family whose run holds a counted trial not every reader of the run reads.
MIXED = {("acme", "hidden-trial")}


def _counted(members: list[Task], counts: dict[tuple[str, str], tuple[int, int]]):
    """Each member's `(runs, trials)`, `(0, 0)` for a family with no run."""
    return {task.name: counts.get((task.org, task.name), (0, 0)) for task in members}


@pytest.fixture
async def built(session: AsyncSession, members: list[Task]) -> list[Task]:
    """The members with every run stored and the build recorded, as a finished pass."""
    await _stored(session)
    await _asked(session)  # as the pass deletes the asks it answers
    await stored.record_built_shape(session)
    return members


@pytest.fixture
def live_asked(monkeypatch: pytest.MonkeyPatch) -> list[set[tuple[str, str]]]:
    """The families each call of the live statement was asked for, in order."""
    asked: list[set[tuple[str, str]]] = []
    live = run_list_reads.task_graded_counts

    async def spy(session: AsyncSession, principal: Any, tasks: Any) -> Any:
        """Record the families, then answer as the live statement does."""
        tasks = list(tasks)
        asked.append({(task.org, task.name) for task in tasks})
        return await live(session, principal, tasks)

    monkeypatch.setattr(run_list_reads, "task_graded_counts", spy)
    return asked


async def test_a_stored_run_counts_its_trials_and_those_every_reader_reads(
    session: AsyncSession, built: list[Task]
) -> None:
    """A run's two counts are its counted trials and the ones all its readers read, for
    the graded runs a count reads (a purged run is read by none)."""
    rows = await session.execute(
        sa.select(Task.name, RunListRow.counted_trials, RunListRow.counted_trials_open)
        .join(Task, Task.task_id == RunListRow.task_id)
        .where(RunListRow.graded.is_(True), RunListRow.purged.is_(False))
    )
    assert {name: (counted, opened) for name, counted, opened in rows} == {
        "plain": (2, 2),
        "hidden-trial": (2, 1),
        "uncounted-trial": (1, 1),
        "retried": (1, 1),
        "purged": (1, 1),
        "private-group": (1, 1),
        "private-solo": (1, 1),
        "unreachable": (1, 1),
    }


@pytest.mark.parametrize("reader", [RUNNER, MEMBER, STRANGER, ADMIN])
async def test_the_stored_read_counts_what_each_reader_can_read(
    session: AsyncSession,
    built: list[Task],
    live_asked: list[set[tuple[str, str]]],
    caplog: pytest.LogCaptureFixture,
    reader: str,
) -> None:
    """Every family's hand-written counts come from the rows but the mixed one, which
    the live statement answers and the read logs."""
    with caplog.at_level(logging.WARNING, logger=READS_LOG):
        counts = await graded_counts(session, _as(reader), built)
    assert _counted(built, counts) == {n: c[reader] for n, c in EXPECTED.items()}
    assert live_asked == [MIXED]
    assert "run_list_live_read reason=mixed" in caplog.text


async def test_the_stored_read_counts_what_a_visitor_can_read(
    session: AsyncSession,
    built: list[Task],
    live_asked: list[set[tuple[str, str]]],
) -> None:
    """A visitor's counts come from the rows the same way, the mixed family live."""
    counts = await graded_counts(session, None, built)
    assert _counted(built, counts) == VISITOR
    assert live_asked == [MIXED]


@pytest.mark.parametrize(
    "module", [custom_benchmarks, dataset_reads, task_catalog_search]
)
def test_each_counting_read_calls_the_one_front_door(module: Any) -> None:
    """The members list, dataset reads and catalog search call `graded_counts`."""
    assert module.graded_counts is run_visibility.graded_counts


async def test_the_front_door_counts_from_the_stored_rows(
    session: AsyncSession, built: list[Task], live_asked: list[set[tuple[str, str]]]
) -> None:
    """That entry is the stored read: only the mixed family goes live."""
    counts = await run_visibility.graded_counts(session, _as(RUNNER), built)
    assert _counted(built, counts) == {n: c[RUNNER] for n, c in EXPECTED.items()}
    assert live_asked == [MIXED]


async def _gate_statements(session: AsyncSession, call: Any) -> list[str]:
    """The statements *call* runs that read `run_list_asks`, the count gate."""
    statements: list[str] = []
    connection = await session.connection()

    def capture(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        """Retain each statement the call runs."""
        statements.append(statement)

    sa.event.listen(connection.sync_connection, "before_cursor_execute", capture)
    try:
        await call()
    finally:
        sa.event.remove(connection.sync_connection, "before_cursor_execute", capture)
    return [sql for sql in statements if "run_list_asks" in sql]


async def test_the_members_list_counts_through_the_gate(
    session: AsyncSession, members: list[Task]
) -> None:
    """`list_members` calls the front door: its page runs the count gate once."""
    benchmark_id = await session.scalar(
        sa.select(CustomBenchmarkTask.benchmark_id).where(
            CustomBenchmarkTask.task_id == members[0].task_id
        )
    )
    assert benchmark_id is not None
    gates = await _gate_statements(
        session,
        lambda: custom_benchmarks.list_members(
            session, _as(RUNNER), benchmark_id, limit=50, offset=0
        ),
    )
    assert len(gates) == 1


async def test_the_catalog_search_counts_through_the_gate(
    session: AsyncSession, users: Any
) -> None:
    """`search_catalog` calls the front door: its page runs the count gate once."""
    await _catalog(session, 2)
    await session.flush()
    gates = await _gate_statements(
        session,
        lambda: task_catalog_search.search_catalog(
            session, task_catalog_search.CatalogFilters(), seed="s", limit=50, offset=0
        ),
    )
    assert len(gates) == 1


def test_the_count_gate_is_cached_whatever_families_it_asks() -> None:
    """One cache key serves the gate for any asked families, so it compiles once."""
    viewer = run_list_reads.Viewer(None, ["audience:public"], [])

    def key(families: list[tuple[str, str]]) -> object:
        """The cache key of the gate over *families*."""
        gate = run_list_reads._moving(
            run_list_reads._conditions(viewer, RunFilters(graded_only=True)),
            graded_run_conditions(None),
            families=run_list_reads._asked_families(families),
        )
        return sa.select(gate)._generate_cache_key()

    one, two = key([("acme", "plain")]), key([("acme", "plain"), ("acme", "other")])
    assert one is not None
    assert one == two


@pytest.mark.parametrize("reader", [RUNNER, STRANGER])
async def test_a_read_before_a_build_finishes_is_the_live_statements(
    session: AsyncSession,
    members: list[Task],
    live_asked: list[set[tuple[str, str]]],
    caplog: pytest.LogCaptureFixture,
    reader: str,
) -> None:
    """With rows stored but no build recorded, every family is asked of the live
    statement and the read logs why."""
    await _stored(session)
    principal = Principal(user_id=reader, role=Role.CONTRIBUTOR)
    with caplog.at_level(logging.WARNING, logger=READS_LOG):
        counts = await graded_counts(session, principal, members)
    assert _counted(members, counts) == {n: c[reader] for n, c in EXPECTED.items()}
    assert live_asked == [{(task.org, task.name) for task in members}]
    assert "run_list_live_read reason=building" in caplog.text


@pytest.mark.parametrize(
    "change",
    [
        {"shape": "sha256:older"},
        {"counted_trials": None},
        {"counted_trials_open": None},
    ],
    ids=["another shape", "no counted trials", "no open trials"],
)
async def test_a_run_whose_row_cannot_answer_sends_only_its_family_live(
    session: AsyncSession,
    built: list[Task],
    live_asked: list[set[tuple[str, str]]],
    change: dict[str, Any],
) -> None:
    """One stored run of another shape or with a count unset is answered by the live
    statement together with the mixed family; the rest stay with the rows."""
    plain = next(task for task in built if task.name == "plain")
    await session.execute(
        sa.update(RunListRow)
        .where(RunListRow.task_id == plain.task_id)
        .values(**change)
    )
    principal = Principal(user_id=RUNNER, role=Role.CONTRIBUTOR)
    counts = await graded_counts(session, principal, built)
    assert _counted(built, counts) == {n: c[RUNNER] for n, c in EXPECTED.items()}
    assert live_asked == [MIXED | {("acme", "plain")}]


@pytest.mark.parametrize("reader", [RUNNER, MEMBER, STRANGER, ADMIN])
async def test_a_run_whose_ask_waits_sends_only_its_family_live(
    session: AsyncSession,
    built: list[Task],
    live_asked: list[set[tuple[str, str]]],
    reader: str,
) -> None:
    """A trial that starts counting in a run that stays graded leaves its row's totals
    old, so the run's waiting ask sends that family live; the other families stay."""
    task = next(task for task in built if task.name == "uncounted-trial")
    await session.execute(
        sa.update(Trial)
        .where(Trial.task_id == task.task_id)
        .values(exception_type=None)
    )
    run = await session.scalar(
        sa.select(RunListRow.job_id).where(RunListRow.task_id == task.task_id)
    )
    waiting = sa.select(sa.func.count()).where(RunListAsk.job_id == run)
    assert await session.scalar(waiting) == 1  # the trial write asked for its run
    counts = await graded_counts(session, _as(reader), built)
    expected = {n: c[reader] for n, c in EXPECTED.items()} | {"uncounted-trial": (1, 2)}
    assert _counted(built, counts) == expected
    assert live_asked == [MIXED | {("acme", "uncounted-trial")}]


@pytest.mark.parametrize("reader", [RUNNER, STRANGER])
async def test_an_ask_that_moves_a_run_out_of_the_graded_set_sends_every_family_live(
    session: AsyncSession,
    built: list[Task],
    live_asked: list[set[tuple[str, str]]],
    caplog: pytest.LogCaptureFixture,
    reader: str,
) -> None:
    """A run that stops being graded while its ask waits sends the whole read to the
    live statement, and the read logs `pending`."""
    plain = next(task for task in built if task.name == "plain")
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.task_id == plain.task_id)
        .values(status=RunStatus.RUNNING, finished_at=None)
    )
    run = await session.scalar(
        sa.select(RunListRow.job_id).where(RunListRow.task_id == plain.task_id)
    )
    waiting = sa.select(sa.func.count()).where(RunListAsk.job_id == run)
    assert await session.scalar(waiting) == 1  # the write asked for its run
    with caplog.at_level(logging.WARNING, logger=READS_LOG):
        counts = await graded_counts(session, _as(reader), built)
    expected = {n: c[reader] for n, c in EXPECTED.items()} | {"plain": (0, 0)}
    assert _counted(built, counts) == expected
    assert live_asked == [{(task.org, task.name) for task in built}]
    assert "run_list_live_read reason=pending" in caplog.text


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("viewer", list(VIEWERS))
async def test_each_viewer_counts_every_kind_of_run_as_the_live_statement_does(
    session: AsyncSession, users: Any, viewer: str, state: str
) -> None:
    """Over the corpus of every kind of run, live-shared and hidden-trial ones included,
    each viewer's stored counts are the live statement's under every share state."""
    jobs, benchmark, successor = await _parity_corpus(
        session, include_unapproved_skill2env_cases=True
    )
    await _grant_state(session, benchmark, successor, state)
    await _stored(session)
    await _asked(session)
    await stored.record_built_shape(session)
    tasks = list(await session.scalars(sa.select(Task)))
    principal = VIEWERS[viewer]
    counts = await graded_counts(session, principal, tasks)
    assert counts == await task_graded_counts(session, principal, tasks)
    assert any(runs for runs, _trials in counts.values())


async def test_a_live_shared_runs_trial_is_open_only_where_its_share_reaches_no_more(
    session: AsyncSession, users: Any
) -> None:
    """A run whose share is answered per reader counts a trial as open when every reader
    of the run reads it: a public trial, but not a private run's own."""
    jobs, _benchmark, _successor = await _parity_corpus(
        session, include_unapproved_skill2env_cases=True
    )
    await _stored(session)
    held = {
        name: (row.live_check, row.counted_trials, row.counted_trials_open)
        for name in ("retry of legacy parent", "private under changed version")
        if (row := await session.get(RunListRow, jobs[name].job_id)) is not None
    }
    assert held == {
        "retry of legacy parent": (True, 1, 1),
        "private under changed version": (True, 1, 0),
    }


async def test_another_judges_added_grade_is_no_run_to_either_count(
    session: AsyncSession, members: list[Task]
) -> None:
    """A run counts until it is another judge's grade, which the live statement leaves
    out as the rows do, so a finished build never drops a counted run."""
    plain = next(task for task in members if task.name == "plain")
    first = await session.scalar(
        sa.select(Trial).where(Trial.task_id == plain.task_id).limit(1)
    )
    assert first is not None
    judged = await _graded(session, plain, by=RUNNER)
    runner = _as(RUNNER)
    assert (await task_graded_counts(session, runner, members))[("acme", "plain")] == (
        2,
        3,
    )
    judged.grading_purpose = ADDITIONAL_GRADING
    judged.retry_of_trial_id = first.trial_id
    await session.flush()
    await _stored(session)
    await _asked(session)
    await stored.record_built_shape(session)
    live = await task_graded_counts(session, runner, members)
    assert live[("acme", "plain")] == (1, 2)
    assert await graded_counts(session, runner, members) == live
