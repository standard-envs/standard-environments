"""The failure trace's execution and evidence choice, without a database (STA-67)."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

from run_group_summary_support import _migration

from ge_api.services.run_group_failures import (
    ChildJobState,
    FailureTrialEvidence,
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
    assert matching_failure_trial(rows, "grader refused") == first


def test_a_single_trial_is_linked_when_no_text_matches() -> None:
    """One attempt is the only evidence there is, whatever the stored text says."""
    only = uuid4()
    assert (
        matching_failure_trial(
            [FailureTrialEvidence(only, None, None, None)], "agent_execution"
        )
        == only
    )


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
        RunRead(job_id=failed, kind="harbor_run", status="failed"),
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
