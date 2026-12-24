"""The score drain's steps: the savepoint retry, a failed family's stamped rows, the
mark decision and the skipped families' marks, with the session and readers mocked."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from score_drain_support import _queued, _session
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import DBAPIError
from sqlalchemy.sql.dml import Delete

from ge_api.services import (
    analyze_rebuild,
    analyze_stats,
    canonical_task_counts,
    completed_rounds,
    leaderboard_totals,
    publication_ranking,
    run_ends,
)
from ge_api.services import score_projection as sp
from ge_api.services.lock_order import LockOrderError

FAMILY = ("acme", "task")
RUN = uuid4()


class _Orig(Exception):
    """A driver error carrying the SQLSTATE the drain classifies."""

    def __init__(self, sqlstate: str | None) -> None:
        """Carry *sqlstate*, None for a driver that reports none."""
        super().__init__("driver error")
        if sqlstate is not None:
            self.sqlstate = sqlstate


def _db_error(sqlstate: str | None) -> DBAPIError:
    """The database error a statement raises with this SQLSTATE."""
    return DBAPIError("SELECT 1", {}, _Orig(sqlstate))


def _params(session: Any) -> list[Any]:
    """The bound values of the last statement the session executed."""
    return list(session.execute.await_args.args[0].compile().params.values())


def _work(*outcomes: BaseException | None) -> AsyncMock:
    """A unit of work that raises or returns each outcome in turn."""
    return AsyncMock(side_effect=outcomes)


async def test_work_that_finishes_runs_once_in_a_savepoint() -> None:
    """Work that finishes returns no error after one savepoint."""
    session, work = _session(), _work(None)

    assert await sp._isolated(session, work) is None

    assert len(session.savepoints) == 1
    work.assert_awaited_once()


@pytest.mark.parametrize(
    "state",
    [
        pytest.param("40001", id="serialization-failure"),
        pytest.param("40P01", id="deadlock"),
        pytest.param("55P03", id="lock-not-available"),
    ],
)
async def test_a_transient_failure_is_retried_in_a_fresh_savepoint(state) -> None:
    """A serialization failure, deadlock or lock timeout runs the work again, and the
    second try's success is the answer."""
    session, work = _session(), _work(_db_error(state), None)

    assert await sp._isolated(session, work) is None

    assert len(session.savepoints) == 2
    assert work.await_count == 2


async def test_a_failure_that_stays_transient_stops_after_the_attempts() -> None:
    """A transient failure on every try returns the last error after exactly
    `TRANSIENT_ATTEMPTS` savepoints."""
    errors = [_db_error("40001") for _ in range(sp.TRANSIENT_ATTEMPTS + 2)]
    session, work = _session(), _work(*errors)

    assert await sp._isolated(session, work) is errors[sp.TRANSIENT_ATTEMPTS - 1]

    assert len(session.savepoints) == sp.TRANSIENT_ATTEMPTS


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(_db_error("23505"), id="other-sqlstate"),
        pytest.param(_db_error(None), id="no-sqlstate"),
        pytest.param(ValueError("bug"), id="not-a-database-error"),
    ],
)
async def test_any_other_failure_is_returned_without_a_retry(error) -> None:
    """A failure that is no transient state is the answer after the first savepoint."""
    session, work = _session(), _work(error, None)

    assert await sp._isolated(session, work) is error

    assert len(session.savepoints) == 1


async def test_a_lock_order_error_is_never_swallowed() -> None:
    """A lock taken out of order escapes the savepoint to its caller."""
    session, work = _session(), _work(LockOrderError("owners before families"))

    with pytest.raises(LockOrderError):
        await sp._isolated(session, work)

    assert len(session.savepoints) == 1


async def test_a_failed_family_keeps_its_rows_stamped_and_remembered(caplog) -> None:
    """A failure is logged by family and stamps its queue rows with the time and the
    error; the session remembers the rows so its commit leaves them for the next try."""
    session = _session()
    session.info[sp.FAILED_KEY] = {1}

    with caplog.at_level(logging.WARNING, logger=sp.logger.name):
        await sp._fail(session, [3, 4], "acme/task", ValueError("boom"))

    assert caplog.records[0].getMessage() == (
        "score projection failed family=acme/task type=ValueError error=boom"
    )
    assert [3, 4] in _params(session)
    assert "ValueError: boom" in _params(session)
    assert "failed_at=clock_timestamp()" in str(session.execute.await_args.args[0])
    assert session.info[sp.FAILED_KEY] == {1, 3, 4}


async def test_a_long_error_is_stamped_to_the_column_width() -> None:
    """The stamped error text is its type, a colon and its message, cut to 2,000
    characters."""
    session = _session()

    await sp._fail(session, [7], "acme/task", RuntimeError("x" * 3000))

    stamped = next(v for v in _params(session) if isinstance(v, str))
    assert stamped == ("RuntimeError: " + "x" * 3000)[:2000]
    assert len(stamped) == 2000


async def test_a_dequeue_deletes_the_rows_it_names() -> None:
    """A DELETE of the score queue binds exactly the queue ids it was given."""
    session = _session()

    await sp._dequeue(session, [5, 6])

    session.execute.assert_awaited_once()
    statement = session.execute.await_args.args[0]
    assert isinstance(statement, Delete)
    assert statement.entity_description["entity"] is sp.ScoreRefreshQueue
    assert [5, 6] in _params(session)


async def test_no_rows_are_checked_against_the_queue_when_none_are_left() -> None:
    """With no rows to check, the queue is not read."""
    session = _session()

    assert await sp._still_queued(session, []) == []

    session.scalars.assert_not_awaited()


async def test_only_the_rows_still_in_the_queue_are_kept_in_order() -> None:
    """A row a faster drain already projected and dequeued is dropped; the rest keep
    their order."""
    rows = [_queued(n) for n in (1, 2, 3)]
    session = _session(scalars={"score_refresh_queue.queue_id": [3, 1]})

    assert await sp._still_queued(session, rows) == [rows[0], rows[2]]


def _ends(
    monkeypatch, *, closed=(), going=False, finished=(), ended=(), runs=None
) -> Any:
    """Patch the run-end readers `_decide` imports: *closed* and *going* are what the
    run read finds, *finished* and *ended* what those runs hold, *runs* each job's."""
    ends = SimpleNamespace(
        runs_ended=AsyncMock(return_value=(set(closed), going)),
        settled_runs=AsyncMock(side_effect=lambda _s, jobs: {runs[j] for j in jobs}),
        run_jobs=AsyncMock(return_value=set(finished)),
        run_families=AsyncMock(return_value=set(ended)),
    )
    for name, reader in vars(ends).items():
        monkeypatch.setattr(run_ends, name, reader)
    return ends


async def _decided(rows, *, alive=(), holds=False, planned=()) -> Any:
    """Decide *rows* as one family with *alive* the jobs still stored and unpurged and
    *holds* whether they hold a public trial; returns the session and the plan."""
    hides = dict.fromkeys(("counted_trial", "private", "owner_only", "draft"), False)
    session = _session(
        scalars={"job_submissions.job_id": alive},
        executes={
            "job_submissions.job_id": [
                SimpleNamespace(job_id=job, holds_trial=holds, **hides) for job in alive
            ]
        },
    )
    session.scalar = AsyncMock(return_value=holds)
    plan = sp._Plan(rows, {row.job_id for row in rows if row.job_id})
    await sp._decide(session, plan, {}, planned)
    return session, plan


JOB = uuid4()
OTHER = ("acme", "other")


@pytest.mark.parametrize(
    ("rows", "alive", "holds", "closed", "going", "removes", "marks", "marks_family"),
    [
        pytest.param(
            [_queued(1)],
            (),
            False,
            {RUN},
            False,
            True,
            {FAMILY, OTHER},
            True,
            id="task-change",
        ),
        pytest.param(
            [_queued(1, queued_by_insert=True)],
            (),
            False,
            set(),
            False,
            False,
            {FAMILY},
            True,
            id="family-wide-insert",
        ),
        pytest.param(
            [_queued(1, JOB)],
            (),
            True,
            {RUN},
            False,
            True,
            {FAMILY, OTHER},
            True,
            id="job-gone",
        ),
        pytest.param(
            [_queued(1, JOB)],
            (JOB,),
            True,
            set(),
            True,
            False,
            {FAMILY},
            False,
            id="mid-run",
        ),
        pytest.param(
            [_queued(1, JOB)],
            (JOB,),
            False,
            set(),
            False,
            False,
            set(),
            False,
            id="launch",
        ),
        pytest.param(
            [_queued(1, JOB)],
            (JOB,),
            False,
            {RUN},
            False,
            False,
            {FAMILY, OTHER},
            False,
            id="run-ended",
        ),
        pytest.param(
            [_queued(1, JOB)],
            (JOB,),
            True,
            set(),
            False,
            False,
            {FAMILY},
            False,
            id="no-run",
        ),
        pytest.param(
            [_queued(1, JOB)],
            (JOB,),
            True,
            {RUN},
            False,
            False,
            {FAMILY, OTHER},
            False,
            id="trial-and-run-ended",
        ),
    ],
)
async def test_a_family_marks_the_boards_its_rows_and_runs_ask_for(
    monkeypatch, rows, alive, holds, closed, going, removes, marks, marks_family
) -> None:
    """A family's decision names the boards it marks: all after a task change or a
    gone job, its own while a run goes, those of a run that ended, none for a launch."""
    ended = {OTHER}
    ends = _ends(monkeypatch, closed=closed, going=going, finished={JOB}, ended=ended)
    ends.run_families.side_effect = lambda _s, runs: ended if runs else set()

    _, plan = await _decided(rows, alive=alive, holds=holds, planned={RUN})

    assert (plan.marks, plan.marks_family) == (marks, marks_family)
    assert (plan.closed, plan.going) == (closed, going)
    assert plan.removes is removes


LAST = uuid4()
LATER_RUN = uuid4()
THIRD = ("acme", "third")
#: The row of a commit that only re-read JOB's trace.
REREAD = _queued(1, JOB, drain_only=True)


@pytest.mark.parametrize(
    ("rows", "last_run", "closed", "going", "ends", "marks"),
    [
        pytest.param([REREAD], RUN, {RUN}, False, set(), {FAMILY}, id="old"),
        pytest.param([REREAD], RUN, set(), True, set(), {FAMILY}, id="going"),
        pytest.param(
            [REREAD, _queued(2, LAST)],
            RUN,
            {RUN},
            False,
            {RUN},
            {FAMILY, OTHER},
            id="beside-the-runs-last-job",
        ),
        pytest.param(
            [_queued(1, LAST, drain_only=True), _queued(2, LAST)],
            RUN,
            {RUN},
            False,
            {RUN},
            {FAMILY, OTHER},
            id="of-the-last-job-itself",
        ),
        pytest.param(
            [REREAD, _queued(2, LAST)],
            LATER_RUN,
            {RUN, LATER_RUN},
            False,
            {LATER_RUN},
            {FAMILY, THIRD},
            id="beside-another-runs-end",
        ),
    ],
)
async def test_a_trace_reread_ends_no_run(
    monkeypatch, rows, last_run, closed, going, ends, marks
) -> None:
    """A re-read marks its own family's boards; only a job whose own row is queued too
    ends its run, for every family that run touched."""
    held = {RUN: OTHER, LATER_RUN: THIRD}
    readers = _ends(
        monkeypatch, closed=closed, going=going, runs={JOB: RUN, LAST: last_run}
    )
    readers.run_families.side_effect = lambda _s, runs: {held[run] for run in runs}

    _, plan = await _decided(rows, alive=(JOB, LAST), holds=True, planned=closed)

    assert (plan.closed, plan.going) == (ends, going)
    assert plan.marks == marks
    assert readers.runs_ended.await_args.args[1] == plan.jobs


@pytest.mark.parametrize(
    ("row", "families", "at_once", "cause"),
    [
        pytest.param(REREAD, {FAMILY}, False, "score_data", id="re-read"),
        pytest.param(
            _queued(1, JOB), {FAMILY, OTHER}, True, "run_completion", id="run-ended"
        ),
    ],
)
async def test_only_a_runs_end_asks_past_the_gap(
    monkeypatch, row, families, at_once, cause
) -> None:
    """A re-read of a finished run asks for its own family's boards and lets the ask
    join others; the run's end asks for every board of the run at once."""
    ends = _ends(monkeypatch, closed={RUN}, finished={JOB}, runs={JOB: RUN})
    ends.run_families.side_effect = lambda _s, runs: {OTHER} if runs else set()
    owner = ("dataset", uuid4())
    patched = _boards(monkeypatch, [owner])
    monkeypatch.setattr(sp, "project_changes", AsyncMock(return_value={}))
    monkeypatch.setattr(sp, "_note_projection", Mock())
    monkeypatch.setattr(sp, "_dequeue", AsyncMock())
    session, plan = await _decided([row], alive=(JOB,), holds=True, planned={RUN})

    await sp._project_and_mark(
        session, *FAMILY, plan, sp._Tally(board=Mock(), line=Mock())
    )

    patched.mark_family_boards.assert_awaited_once_with(
        session, families, jobs={JOB}, settled=None
    )
    patched.request_rebuilds.assert_called_once_with(
        session, [owner], run_finished=at_once, causes={owner: {cause}}
    )


async def test_the_run_end_read_is_given_the_jobs_and_the_runs_in_the_plan(
    monkeypatch,
) -> None:
    """The family's jobs and the runs the drain planned go to the run-end read."""
    ends = _ends(monkeypatch)

    _, plan = await _decided([_queued(1, JOB)], alive=(JOB,), planned={RUN})

    ends.runs_ended.assert_awaited_once()
    assert ends.runs_ended.await_args.args[1:] == ({JOB}, {RUN})
    assert plan.jobs == {JOB}


async def test_the_runs_the_run_end_read_closed_go_to_both_run_readers(
    monkeypatch,
) -> None:
    """The jobs and the families of the runs that ended are read for exactly the runs
    the run-end read closed, not the runs the drain planned."""
    closed = {uuid4()}
    ends = _ends(monkeypatch, closed=closed, finished={JOB}, ended={OTHER})

    session, plan = await _decided([_queued(1, JOB)], alive=(JOB,), planned={RUN})

    assert ends.run_jobs.await_args.args == (session, closed)
    assert ends.run_families.await_args.args == (session, closed)
    assert (plan.finished, plan.ended) == ({JOB}, {OTHER})


async def test_a_task_change_needs_no_trial_or_job_read(monkeypatch) -> None:
    """A task change marks without reading jobs or trials: neither read is made."""
    _ends(monkeypatch)

    session, plan = await _decided([_queued(1)])

    assert plan.holds is True
    session.scalars.assert_not_awaited()
    session.scalar.assert_not_awaited()


async def test_a_going_run_reads_no_run_families(monkeypatch) -> None:
    """A run still going marks its own board and reads no run's jobs or families."""
    ends = _ends(monkeypatch, going=True)

    await _decided([_queued(1, JOB)], alive=(JOB,), holds=True)

    ends.run_jobs.assert_not_awaited()
    ends.run_families.assert_not_awaited()


def _boards(monkeypatch, owners=()) -> SimpleNamespace:
    """Patch the board, total and rebuild readers `_mark_skipped` imports."""
    patched = SimpleNamespace(
        mark_family_boards=AsyncMock(return_value=list(owners)),
        mark_round_registry=AsyncMock(),
        store_task_totals=AsyncMock(),
        refresh_publication_run_counts=AsyncMock(),
        refresh_canonical_task_counts=AsyncMock(),
        request_rebuilds=Mock(),
    )
    for module, name in (
        (analyze_stats, "mark_family_boards"),
        (completed_rounds, "mark_round_registry"),
        (leaderboard_totals, "store_task_totals"),
        (publication_ranking, "refresh_publication_run_counts"),
        (canonical_task_counts, "refresh_canonical_task_counts"),
        (analyze_rebuild, "request_rebuilds"),
    ):
        monkeypatch.setattr(module, name, getattr(patched, name))
    return patched


SKIPPED = {FAMILY: [1, 2], OTHER: [3]}


async def test_skipped_families_are_dequeued_and_their_boards_marked_once(
    monkeypatch,
) -> None:
    """The skipped families' rows leave the queue and their datasets, boards and totals
    are marked once, the owners asked to rebuild."""
    owners = [("acme", uuid4())]
    patched = _boards(monkeypatch, owners)
    session = _session()

    assert await sp._mark_skipped(session, dict(SKIPPED)) == 0

    families = set(SKIPPED)
    patched.mark_round_registry.assert_awaited_once_with(session, families)
    patched.mark_family_boards.assert_awaited_once_with(session, families)
    patched.request_rebuilds.assert_called_once_with(
        session, owners, cause="score_data"
    )
    patched.store_task_totals.assert_awaited_once_with(session, owners, families)
    patched.refresh_publication_run_counts.assert_awaited_once_with(
        session, families=families
    )
    patched.refresh_canonical_task_counts.assert_awaited_once_with(
        session, families=families
    )
    assert [1, 2, 3] in _params(session)
    assert sp.FAILED_KEY not in session.info


async def test_no_rebuild_is_asked_when_no_board_holds_a_skipped_family(
    monkeypatch,
) -> None:
    """A skipped family no board holds still clears its totals but asks no rebuild."""
    patched = _boards(monkeypatch)
    session = _session()

    assert await sp._mark_skipped(session, dict(SKIPPED)) == 0

    patched.request_rebuilds.assert_not_called()
    patched.store_task_totals.assert_awaited_once_with(session, [], set(SKIPPED))


async def test_a_failed_mark_keeps_the_skipped_rows_and_counts_their_families(
    monkeypatch,
) -> None:
    """A mark that fails leaves every skipped row stamped in the queue, and the count
    returned is the families that were not marked."""
    patched = _boards(monkeypatch)
    patched.mark_round_registry.side_effect = RuntimeError("registry down")
    session = _session()

    assert await sp._mark_skipped(session, dict(SKIPPED)) == len(SKIPPED)

    assert session.info[sp.FAILED_KEY] == {1, 2, 3}
    assert "RuntimeError: registry down" in _params(session)
    patched.request_rebuilds.assert_not_called()


async def test_still_queued_and_dequeue_lock_with_skip_locked() -> None:
    """`_still_queued` and `_dequeue` lock rows in `queue_id` order with
    `FOR UPDATE SKIP LOCKED`, so drains never deadlock with writers bumping a row."""
    rows = [_queued(3), _queued(1)]
    session = _session(scalars={"score_refresh_queue.queue_id": [1, 3]})

    assert await sp._still_queued(session, rows) == rows

    select_stmt = session.scalars.await_args.args[0]
    select_sql = str(select_stmt.compile(dialect=postgresql.dialect()))
    assert "ORDER BY score_refresh_queue.queue_id" in select_sql
    assert "FOR UPDATE SKIP LOCKED" in select_sql

    await sp._dequeue(session, [3, 1])
    delete_stmt = session.execute.await_args.args[0]
    delete_sql = str(delete_stmt.compile(dialect=postgresql.dialect()))
    assert "ORDER BY score_refresh_queue.queue_id" in delete_sql
    assert "FOR UPDATE SKIP LOCKED" in delete_sql

    await sp._fail(session, [3, 1], "acme/task", RuntimeError("boom"))
    fail_stmt = session.execute.await_args.args[0]
    fail_sql = str(fail_stmt.compile(dialect=postgresql.dialect()))
    assert "ORDER BY score_refresh_queue.queue_id" in fail_sql
    assert "FOR UPDATE SKIP LOCKED" in fail_sql


class _Queue:
    """A score queue in memory whose sessions answer `_project_families`' statements;
    a family choice is answered by the rule `test_the_next_family...` pins in SQL."""

    def __init__(self, rows: list[SimpleNamespace]) -> None:
        """Hold *rows* and record the pages read and families drained."""
        self.rows = rows
        self.pages: list[str] = []
        self.drained: list[tuple[str, list[int]]] = []

    async def scalar(self, _stmt: Any) -> Any:
        """Serve the starting `max(queue_id)` high-water mark."""
        return max(row.queue_id for row in self.rows)

    async def scalars(self, stmt: Any) -> list[int]:
        """The ids asked for that are still queued."""
        [ids] = stmt.compile(dialect=postgresql.dialect()).params.values()
        return [row.queue_id for row in self.rows if row.queue_id in ids]

    async def execute(self, stmt: Any) -> Any:
        """Answer a sweep page, a family choice or a family's rows."""
        compiled = stmt.compile(dialect=postgresql.dialect())
        sql, params = str(compiled), compiled.params
        if "SELECT DISTINCT" in sql:
            self.pages.append(sql)
            named = sorted({(r.task_org, r.task_name) for r in self.rows})
            text = [v for v in params.values() if isinstance(v, str)]
            after = tuple(text) if text else ("", "")
            page = [f for f in named if f > after][: sp.SWEEP_FAMILIES]
            return SimpleNamespace(all=lambda: page)
        if "ORDER BY" in sql:
            [left] = [v for v in params.values() if isinstance(v, list)]
            up_to = params["queue_id_1"]
            waiting = [
                (r.drain_only and r.job_id is not None, r.queue_id, r)
                for r in self.rows
                if r.queue_id not in left
            ]
            waiting = [w for w in waiting if not w[0] or w[1] <= up_to]
            first = min(waiting, key=lambda w: w[:2])[2] if waiting else None
            return SimpleNamespace(first=lambda: first)
        if "unnest" in sql.lower():
            return SimpleNamespace(all=lambda: list(self.rows))
        family = (params["task_org_1"], params["task_name_1"])
        held = [r for r in self.rows if (r.task_org, r.task_name) == family]
        return SimpleNamespace(all=lambda: held)

    async def commit(self) -> None:
        """Commit nothing."""

    @asynccontextmanager
    async def begin(self):
        """Yield this session inside a mocked transaction."""
        yield self

    @asynccontextmanager
    async def sessions(self):
        """Yield this queue as a session."""
        yield self


async def _run_pass(
    monkeypatch: pytest.MonkeyPatch,
    queue: _Queue,
    during: dict[str, Any] | None = None,
) -> int:
    """Run one pass over *queue*, calling *during* a family's drain; a row that is
    `kept` stays queued after its turn, as a failed or a writer's row does."""

    async def drain(_session: Any, queued: Any) -> int:
        """Record the family, drop its rows and run what happens meanwhile."""
        name = queued[0].task_name
        queue.drained.append((name, [row.queue_id for row in queued]))
        assert len(queue.drained) < 20, "the pass does not end"
        queue.rows = [
            r for r in queue.rows if r not in queued or getattr(r, "kept", False)
        ]
        if during and name in during:
            during.pop(name)()
        return 0

    async def skip(_session: Any, held: Any) -> list[Any]:
        """Skip no row."""
        return list(held)

    monkeypatch.setattr(sp, "drain", drain)
    monkeypatch.setattr(sp, "skip_unscored", skip)
    return await sp._project_families(queue.sessions, retry_failed=False)  # type: ignore[arg-type]


def _reread(queue_id: int, name: str, **fields: Any) -> SimpleNamespace:
    """A queue row of a metric re-read: drain-only and naming a job."""
    return _queued(queue_id, uuid4(), task_name=name, drain_only=True, **fields)


async def test_the_next_family_is_a_persons_oldest_change_then_the_oldest_re_read() -> (
    None
):
    """Rows that are not drain-only with a job sort first, each kind by queue id; only
    a re-read is held to the pass's start, and a failed row waits for a retry pass."""
    seen: list[str] = []

    async def execute(stmt: Any) -> Any:
        """Record the statement and answer one family."""
        compiled = stmt.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
        seen.append(" ".join(str(compiled).split()).replace("score_refresh_queue.", ""))
        return SimpleNamespace(first=lambda: _queued(1))

    session = SimpleNamespace(execute=execute)
    for retry in (False, True):
        family = await sp._next_family(
            session,  # type: ignore[arg-type]
            retry_failed=retry,
            up_to=42,
            left=[7, 9],
        )
        assert family == ("acme", "task")

    chosen = (
        "SELECT task_org, task_name FROM score_refresh_queue "
        "WHERE (NOT (drain_only AND job_id IS NOT NULL) OR queue_id <= 42) "
        "AND queue_id != ALL (ARRAY[7, 9]){} "
        "ORDER BY drain_only AND job_id IS NOT NULL, queue_id LIMIT 1"
    )
    assert seen == [chosen.format(" AND failed_at IS NULL"), chosen.format("")]


async def test_a_change_queued_during_a_pass_is_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A person's change made while a re-read's family drains is taken right after it;
    a re-read queued meanwhile waits for the next pass."""
    queue = _Queue([_reread(1, "z"), _reread(2, "a")])

    def meanwhile() -> None:
        """Queue one change of each kind."""
        queue.rows += [_reread(3, "b"), _queued(4, task_name="person")]

    done = await _run_pass(monkeypatch, queue, {"z": meanwhile})

    assert [name for name, _ in queue.drained] == ["z", "person", "a"]
    assert done == 3
    assert [row.queue_id for row in queue.rows] == [3]


async def test_a_family_holding_both_kinds_goes_whole_with_peoples_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One ordinary or access-trigger row moves its family's re-reads up with it."""
    queue = _Queue(
        [
            _reread(1, "only"),
            _reread(2, "mixed"),
            _queued(3, task_name="mixed"),
            _queued(4, task_name="shared", drain_only=True),
        ]
    )
    await _run_pass(monkeypatch, queue)

    assert queue.drained == [("mixed", [2, 3]), ("shared", [4]), ("only", [1])]


async def test_a_row_left_queued_is_taken_once_a_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row that failed or that a writer held does not hold the pass; the next pass
    remembers nothing of it and takes it again."""
    stuck = _queued(1, task_name="stuck", kept=True)
    queue = _Queue([stuck, _reread(2, "later")])
    await _run_pass(monkeypatch, queue)
    await _run_pass(monkeypatch, queue)

    assert [name for name, _ in queue.drained] == ["stuck", "later", "stuck"]


async def test_the_unscored_sweep_pages_by_name_before_the_first_family(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sweep reads families in keyset pages of `SWEEP_FAMILIES` up to the starting
    high-water mark, and the drain reads none."""
    monkeypatch.setattr(sp, "SWEEP_FAMILIES", 2)
    queue = _Queue([_queued(i, task_name=name) for i, name in enumerate("cab", 1)])
    await _run_pass(monkeypatch, queue)

    assert len(queue.pages) == 2
    for sql in queue.pages:
        assert "score_refresh_queue.queue_id <=" in sql and "LIMIT" in sql
        assert (
            "ORDER BY score_refresh_queue.task_org, score_refresh_queue.task_name"
            in sql
        )
    after = "(score_refresh_queue.task_org, score_refresh_queue.task_name) >"
    assert [after in sql for sql in queue.pages] == [False, True]
    assert [name for name, _ in queue.drained] == ["c", "a", "b"]


async def test_project_families_returns_zero_when_queue_is_empty() -> None:
    """When `max(queue_id)` is NULL, `_project_families` exits without paging."""
    executed: list[Any] = []

    class _EmptySession:
        """Minimal session returning NULL for `max(queue_id)`."""

        async def scalar(self, _stmt: Any) -> None:
            """Return no high-water mark for an empty queue."""
            return None

        async def execute(self, stmt: Any) -> Any:
            """Record any unexpected page read."""
            executed.append(stmt)
            return SimpleNamespace(all=list)

    @asynccontextmanager
    async def sessions():
        """Yield the empty session."""
        yield _EmptySession()

    assert await sp._project_families(sessions, retry_failed=False) == 0  # type: ignore[arg-type]
    assert executed == []


async def test_waiting_families_page_includes_failed_rows_only_on_retry() -> None:
    """Startup retry (`retry_failed=True`) omits `failed_at IS NULL` so failed families
    are included, while normal drains (`retry_failed=False`) exclude them."""
    seen: list[str] = []

    async def fake_execute(stmt: Any) -> Any:
        """Compile and record the page query, returning one family."""
        seen.append(str(stmt.compile(dialect=postgresql.dialect())))
        return SimpleNamespace(all=lambda: [("acme", "a")])

    session = SimpleNamespace(execute=fake_execute)
    assert await sp._waiting_families_page(
        session,  # type: ignore[arg-type]
        retry_failed=False,
        after=None,
        up_to=42,
    ) == [("acme", "a")]
    assert await sp._waiting_families_page(
        session,  # type: ignore[arg-type]
        retry_failed=True,
        after=None,
        up_to=42,
    ) == [("acme", "a")]

    assert "score_refresh_queue.failed_at IS NULL" in seen[0]
    assert "failed_at" not in seen[1]
    assert all("score_refresh_queue.queue_id <=" in sql for sql in seen)
