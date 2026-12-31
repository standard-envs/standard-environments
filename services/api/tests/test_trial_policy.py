"""The trial policy: did the agent work, does a no-answer count, which grade counts."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.services import trial_policy
from ge_api.services.trial_policy import (
    agent_worked,
    agent_worked_sql,
    counted_grade,
    no_answer_counts,
    timeout_grade_evidence,
)
from ge_core.harbor.attempt_outcome import REFUSAL, SCORE_REASON_KEY


def test_trial_row_tokens_mean_work_whatever_the_payload() -> None:
    """A positive token count on the trial row settles it before the payload is read."""
    assert agent_worked(None, 5) is True
    assert agent_worked("not a payload", 1) is True


@pytest.mark.parametrize("payload", [None, "text", ["step_results"], 7])
@pytest.mark.parametrize("tokens", [None, 0])
def test_no_tokens_and_no_payload_object_means_no_work(
    payload: object, tokens: int | None
) -> None:
    """A payload that is not an object holds no agent result to read."""
    assert agent_worked(payload, tokens) is False


def test_the_trials_own_agent_result_tokens_count_as_work() -> None:
    """Tokens in `agent_result` count, and a result that reports none does not."""
    assert agent_worked({"agent_result": {"n_output_tokens": 3}}, None) is True
    assert agent_worked({"agent_result": {"n_output_tokens": 0}}, None) is False
    assert agent_worked({"agent_result": {}}, None) is False


def test_any_steps_agent_result_tokens_count_as_work() -> None:
    """One step whose agent reported tokens is enough; steps that did not are not."""
    steps = [
        {"agent_result": {"n_output_tokens": 0}},
        {"agent_skipped": True},
        {"agent_result": {"n_output_tokens": 7}},
    ]
    assert agent_worked({"step_results": steps}, None) is True
    assert agent_worked({"step_results": steps[:2]}, None) is False


@pytest.mark.parametrize("steps", [None, {"agent_result": {"n_output_tokens": 9}}])
def test_step_results_that_are_not_a_list_are_ignored(steps: object) -> None:
    """A null or object `step_results` is not walked, so it never names work."""
    assert agent_worked({"step_results": steps}, None) is False


@pytest.mark.parametrize("reported", [True, -5, "9", float("inf"), None])
def test_a_token_count_that_is_not_a_measurement_is_not_work(reported: object) -> None:
    """Booleans, negatives, strings and non-finite numbers are not output tokens."""
    assert agent_worked({"agent_result": {"n_output_tokens": reported}}, None) is False


def test_an_agent_result_that_is_not_an_object_is_not_work() -> None:
    """A trial or step whose `agent_result` is not an object reports no tokens."""
    assert agent_worked({"agent_result": "9 tokens"}, None) is False
    assert agent_worked({"step_results": ["step", None]}, None) is False


def test_only_a_no_answer_record_can_count() -> None:
    """A refusal or an unlabelled trial never counts as a scored no-answer."""
    assert no_answer_counts({SCORE_REASON_KEY: REFUSAL}, 5) is False
    assert no_answer_counts({}, 5) is False
    assert no_answer_counts("no_answer", 5) is False


def test_a_cancelled_grade_is_not_evidence_and_any_other_label_is() -> None:
    """Only the `absent` authority drops a graded agent error from the count."""
    assert timeout_grade_evidence("absent") is False
    assert timeout_grade_evidence(None) is True
    assert timeout_grade_evidence("attested") is True


@pytest.mark.parametrize(
    ("harness", "known", "worked"),
    [("team-harness", 8, True), ("team-harness", 0, False), ("codex", 8, False)],
)
def test_a_teams_known_output_counts_as_work(
    harness: str, known: int, worked: bool
) -> None:
    """A team with no output total still worked when some seat's count shows output; a
    single agent is judged as before."""
    payload = {
        "agent_info": {"name": harness},
        "_ge_retained_metrics": {"known_completion_tokens": known},
    }
    assert agent_worked(payload, None) is worked
    assert no_answer_counts({**payload, SCORE_REASON_KEY: "no_answer"}, None) is worked


def test_the_sql_form_reads_known_output_for_a_team_alone() -> None:
    """The boards' SQL names the harness beside the known output, as Python does."""
    params = agent_worked_sql().compile(dialect=postgresql.dialect()).params
    [path] = [value for value in params.values() if "agent_result" in str(value)]
    assert (
        '(@.agent_info.name == "team-harness"'
        " && @._ge_retained_metrics.known_completion_tokens > 0)"
    ) in path


def test_a_replacing_regrade_counts_only_once_its_job_succeeded_unpurged(
    monkeypatch,
) -> None:
    """A counted grade is complete and not replaced, and any regrade holding it settled:
    Grades and the seat scores both read this one rule."""
    for rule in ("authoritative_trial", "complete_grade"):
        named = MagicMock(return_value=sa.literal_column(rule))
        monkeypatch.setattr(trial_policy, rule, named)
    compiled = counted_grade().compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    assert " ".join(str(compiled).split()) == (
        "authoritative_trial AND complete_grade "
        "AND (job_submissions.retry_of_trial_id IS NULL "
        "OR coalesce(job_submissions.grading_purpose = 'replace', false) IS false "
        "OR job_submissions.status = 'succeeded' "
        "AND job_submissions.purged_at IS NULL)"
    )
