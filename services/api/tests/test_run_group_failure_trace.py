"""The failure trace's execution and evidence choice, without a database (STA-67)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import sqlalchemy as sa
from run_group_summary_support import _migration

from ge_api.services.run_group_failures import (
    ChildJobState,
    FailureTrialEvidence,
    _first_matching_trial,
    failed_execution,
    failure_trials,
    matching_failure_trial,
)
from ge_core.ports.runner import RunStatus


def test_the_failed_state_and_its_job_come_from_one_execution() -> None:
    """The trace takes the erroring state and its job at one index, never mixed."""
    first = ChildJobState(RunStatus.SUCCEEDED, None, None, None, None)
    failed = ChildJobState(
        RunStatus.FAILED,
        RunStatus.FAILED,
        "grader refused to score",
        "grader",
        "verifier_not_scored",
    )
    jobs = [uuid4(), uuid4()]
    assert failed_execution([first, failed], jobs) == (failed, jobs[1])
    assert failed_execution([first], jobs[:1]) is None


def test_error_text_outranks_a_stage_only_execution() -> None:
    """A later failed execution with text keeps its error and trial link."""
    stage_only = ChildJobState(
        RunStatus.FAILED,
        RunStatus.FAILED,
        None,
        "agent",
        "run_result_missing",
    )
    with_text = ChildJobState(
        RunStatus.FAILED,
        RunStatus.FAILED,
        "grader refused",
        "grader",
        "verifier_not_scored",
    )
    jobs = [uuid4(), uuid4()]
    assert failed_execution([stage_only, with_text], jobs) == (with_text, jobs[1])


def test_a_failed_execution_without_error_text_keeps_its_reason() -> None:
    """A classified failure with no Harbor text is still the child's trace."""
    failed = ChildJobState(
        RunStatus.FAILED,
        RunStatus.FAILED,
        None,
        "agent",
        "run_result_missing",
    )
    job = uuid4()
    assert failed_execution([failed], [job]) == (failed, job)


def test_a_cancelled_sibling_never_outranks_the_failed_execution() -> None:
    """Fail-fast writes the same text on a cancelled sibling; the failed row wins."""
    cancelled = ChildJobState(
        RunStatus.CANCELLED,
        RunStatus.CANCELLED,
        "the group stopped",
        None,
        None,
    )
    failed = ChildJobState(
        RunStatus.FAILED,
        RunStatus.FAILED,
        "the group stopped",
        "agent",
        "agent_execution",
    )
    jobs = [uuid4(), uuid4()]
    assert failed_execution([cancelled, failed], jobs) == (failed, jobs[1])


def test_only_the_attempt_that_named_the_error_is_linked() -> None:
    """Two attempts' evidence is never swapped; an unknown text links nothing."""
    other, named = uuid4(), uuid4()
    rows = [
        FailureTrialEvidence(other, "agent crashed", None, None),
        FailureTrialEvidence(named, "grader refused to score", None, None),
    ]
    assert matching_failure_trial(rows, "grader refused to score") == named
    assert matching_failure_trial(rows, "a code no attempt stored") is None


def test_an_exception_detail_also_names_its_trial() -> None:
    """A grader-stage failure's text is the exception detail it was stored as."""
    passed, failed = uuid4(), uuid4()
    rows = [
        FailureTrialEvidence(passed, None, None, None),
        FailureTrialEvidence(failed, None, "RegradeError", "evidence was refused"),
    ]
    assert matching_failure_trial(rows, "RegradeError: evidence was refused") == failed


def test_identical_failure_text_links_the_first_attempt() -> None:
    """Repeated text links the attempt the writer took, the first in start order."""
    first, second = uuid4(), uuid4()
    rows = [
        FailureTrialEvidence(first, "grader refused", None, None),
        FailureTrialEvidence(second, "grader refused", None, None),
    ]
    assert _first_matching_trial(rows, "grader refused") == first


def test_a_single_trial_is_linked_when_no_text_matches() -> None:
    """One attempt is the only evidence there is, whatever the stored text says."""
    only = uuid4()
    assert (
        matching_failure_trial(
            [FailureTrialEvidence(only, None, None, None)], "agent_execution"
        )
        == only
    )


def test_a_hidden_trial_is_not_attached() -> None:
    """A match outside the viewer's trial ids keeps the row's own decision."""
    from ge_api.routers.runs import with_failure_trial_ids
    from ge_api.schemas import RunRead

    job, hidden = uuid4(), uuid4()
    page = [
        RunRead(
            job_id=job,
            kind="harbor_run",
            status="failed",
            trial_ids=[uuid4()],
        )
    ]
    attached = with_failure_trial_ids(page, {job: hidden})
    assert attached[0].failure_trial_id is None


def test_the_ask_trigger_names_the_failure_columns(monkeypatch) -> None:
    """The upgrade's trigger watches the stage and reason the summary now reads."""
    migration = _migration(
        Path(__file__).resolve().parents[3]
        / "services/api/migrations/versions/20261201_run_group_failure_trace_asks.py"
    )
    calls: list[str] = []
    monkeypatch.setattr(migration.op, "execute", lambda sql: calls.append(str(sql)))

    migration.upgrade()

    assert len(calls) == 1
    assert "OLD.failure_stage" in calls[0]
    assert "NEW.failure_reason" in calls[0]


class _EmptyResult:
    """A query result with no rows."""

    def tuples(self) -> list[tuple[object, ...]]:
        """Return no rows."""
        return []


class _CaptureSession:
    """A session that records the statement instead of executing it."""

    statement: object | None = None

    async def execute(self, statement: object) -> _EmptyResult:
        """Record *statement* and return no rows."""
        self.statement = statement
        return _EmptyResult()


async def test_the_failure_query_reads_in_the_writer_order() -> None:
    """The query orders evidence for repeated identical failure text."""
    session = _CaptureSession()
    await failure_trials(session, {uuid4(): "boom"})  # type: ignore[arg-type]
    sql = str(session.statement)
    assert "ORDER BY trials.job_id, trials.started_at, trials.trial_id" in sql


def test_a_page_attaches_only_the_matched_failure_trial() -> None:
    """The runs page carries each matched trial id without touching other rows."""
    from ge_api.routers.runs import with_failure_trial_ids
    from ge_api.schemas import RunRead

    failed, other = uuid4(), uuid4()
    matched = uuid4()
    page = [
        RunRead(
            job_id=failed,
            kind="harbor_run",
            status="failed",
            trial_ids=[matched],
        ),
        RunRead(job_id=other, kind="harbor_run", status="succeeded"),
    ]
    attached = with_failure_trial_ids(page, {failed: matched})
    assert attached[0].failure_trial_id == matched
    assert attached[1].failure_trial_id is None
    assert attached[1] is page[1]


def test_only_unresolved_multi_trial_failures_need_a_lookup() -> None:
    """A stored id, a single trial or no error text never triggers the query."""
    from ge_api.routers.runs import failure_candidates
    from ge_api.schemas import RunRead

    job, stored_id, single_id, silent_id = uuid4(), uuid4(), uuid4(), uuid4()
    unresolved = RunRead(
        job_id=job,
        kind="harbor_run",
        status="failed",
        last_error="boom",
        trial_ids=[uuid4(), uuid4()],
    )
    resolved = unresolved.model_copy(
        update={"job_id": stored_id, "failure_trial_id": uuid4()}
    )
    single = unresolved.model_copy(update={"job_id": single_id, "trial_ids": [uuid4()]})
    silent = unresolved.model_copy(update={"job_id": silent_id, "last_error": None})
    assert failure_candidates([unresolved, resolved, single, silent]) == {job: "boom"}


class _ViewerSession:
    """A session that matches the failure to *rows* and admits only *shown* trials."""

    def __init__(self, rows: list[tuple[object, ...]], shown: list[UUID]) -> None:
        """Hold the stored attempt text and the trial ids the viewer may open."""
        self.rows, self.shown = rows, shown
        self.viewer_reads: list[object] = []

    async def execute(self, statement: object) -> SimpleNamespace:
        """Answer the failure query with the stored attempt text."""
        return SimpleNamespace(tuples=lambda: self.rows)

    async def scalars(self, statement: object) -> list[UUID]:
        """Record the viewer's trial read; answer with the ids the viewer may open."""
        self.viewer_reads.append(statement)
        return self.shown


async def _runs_page_failure_id(
    monkeypatch, *, viewer_opens_failed: bool
) -> tuple[UUID | None, UUID, _ViewerSession]:
    """Return what `GET /runs` gives as `failure_trial_id` for a failed two-trial run
    (the second trial holds the failure text), that trial's id, and the session."""
    from ge_api.routers import runs as runs_router
    from ge_api.schemas import RunRead
    from ge_api.services.run_list_reads import RunFilters
    from ge_core.ports.identity import Principal, Role

    job, ok, failed = uuid4(), uuid4(), uuid4()
    item = RunRead(
        job_id=job,
        kind="harbor_run",
        status="failed",
        last_error="boom",
        trial_ids=[ok, failed],
    )
    session = _ViewerSession(
        [(job, ok, None, None, None), (job, failed, "boom", None, None)],
        [ok, failed] if viewer_opens_failed else [ok],
    )
    monkeypatch.setattr(runs_router, "read_runs", AsyncMock(return_value=([item], 1)))
    page = await runs_router.list_runs_route(
        Principal(user_id="dev-stranger", role=Role.CONTRIBUTOR),
        session,  # type: ignore[arg-type]
        SimpleNamespace(max_page_size=100),  # type: ignore[arg-type]
        RunFilters(),
    )
    return page.items[0].failure_trial_id, failed, session


async def test_runs_page_leaves_out_a_failure_trial_the_viewer_cannot_open(
    monkeypatch,
) -> None:
    """The fallback match never names a trial `_visible_failure_trial_id` withheld."""
    named, _failed, _session = await _runs_page_failure_id(
        monkeypatch, viewer_opens_failed=False
    )
    assert named is None


async def test_runs_page_names_a_failure_trial_the_viewer_can_open(monkeypatch) -> None:
    """A matched trial the viewer can open keeps its id on the page."""
    named, failed, _session = await _runs_page_failure_id(
        monkeypatch, viewer_opens_failed=True
    )
    assert named == failed


async def test_runs_page_checks_the_match_under_the_viewer_clause(monkeypatch) -> None:
    """The page's visibility read applies the clause the route builds for the viewer."""
    from ge_api.routers import runs as runs_router

    clause = sa.literal_column("viewer_clause", sa.Boolean)
    monkeypatch.setattr(runs_router, "viewer_trial_clause", lambda _principal: clause)
    _named, _failed, session = await _runs_page_failure_id(
        monkeypatch, viewer_opens_failed=True
    )
    [read] = session.viewer_reads
    assert "trials.trial_id IN" in str(read)
    assert "AND viewer_clause" in str(read)


class _Rows:
    """One scripted query result."""

    def __init__(self, rows: list[tuple[object, ...]]) -> None:
        """Hold *rows* for one execute call."""
        self.rows = rows

    def tuples(self) -> list[tuple[object, ...]]:
        """Return the scripted rows."""
        return self.rows


class _ScriptedSession:
    """A session that returns one scripted result."""

    def __init__(self, rows: list[tuple[object, ...]]) -> None:
        """Hold the rows to return."""
        self.rows = rows

    async def execute(self, statement: object) -> _Rows:
        """Record nothing and return the scripted rows."""
        return _Rows(self.rows)


async def test_group_reads_keep_the_first_repeated_match() -> None:
    """The run-group path passes first=True and keeps the first attempt."""
    job, first, second = uuid4(), uuid4(), uuid4()
    session = _ScriptedSession(
        [(job, first, "boom", None, None), (job, second, "boom", None, None)]
    )
    matched = await failure_trials(
        session,
        {job: "boom"},
        first=True,  # type: ignore[arg-type]
    )
    assert matched == {job: first}
