"""Ticket 166: the agent phase is classified from typed evidence, never from a
reward's value or a substring in the trajectory."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from harbor.models.trial.error_policy import ERROR_POLICIES, policy_for

from ge_core.harbor.attempt_outcome import (
    AGENT_ENVIRONMENT_ERROR,
    AGENT_NO_MODEL_CALLS,
    AGENT_TIMEOUT,
    PROVIDER_UNAVAILABLE,
    TASK_IMAGE_BUILD_FAILED,
    TASK_IMAGE_BUILD_SETUP_FAILED,
    VERIFIER_NOT_SCORED,
    classify_agent_phase,
    classify_collection_lost,
    classify_step_failures,
    collect_agent_final_message,
    collect_agent_model_calls,
    exception_detail,
    recorded_exception,
    trajectory_final_message,
    trajectory_model_calls,
)

FINISHED = {"started_at": "2026-09-03T17:32:58Z", "finished_at": "2026-09-03T17:33:38Z"}
_BUDGET_ERRORS = (
    "AgentTimeoutError",
    "ContextWindowExceededError",
    "OutputTokenExceededError",
    "ContextLengthExceededError",
    "OutputLengthExceededError",
)


def _result(**usage: object) -> dict[str, object]:
    return {
        "agent_result": {
            "n_input_tokens": 0,
            "n_cache_tokens": 0,
            "n_output_tokens": 0,
            "cost_usd": None,
            **usage,
        },
        "agent_execution": FINISHED,
        "exception_info": None,
        "verifier_result": {"rewards": {"reward": 0.0}},
    }


def test_zero_usage_on_a_finished_agent_phase_is_a_failed_attempt() -> None:
    """Live 2026-09-03: goose printed a gateway error, exited 0, and the verifier
    scored the empty answer 0. The attempt failed before any model call."""
    failure = classify_agent_phase(_result(), final_message="Network error")
    assert failure is not None
    assert (failure.phase, failure.code, failure.retryable) == (
        "agent",
        AGENT_NO_MODEL_CALLS,
        True,
    )
    assert failure.message == "Network error"
    assert failure.projection()["code"] == AGENT_NO_MODEL_CALLS


def test_any_model_call_is_not_a_failure_whatever_the_reward_says() -> None:
    assert classify_agent_phase(_result(n_output_tokens=1)) is None
    assert classify_agent_phase(_result(n_input_tokens=12)) is None


def test_trajectory_model_call_outranks_unreported_zero_usage() -> None:
    """Subscription CLIs can emit real ATIF model steps without usage totals."""
    assert classify_agent_phase(_result(), trajectory_model_calls=3) is None
    failure = classify_agent_phase(
        _result(), gateway_requests=0, trajectory_model_calls=3
    )
    assert failure is not None and failure.code == AGENT_NO_MODEL_CALLS


def test_atif_model_call_evidence_is_typed_and_bounded(tmp_path: Path) -> None:
    document = {
        "steps": [
            {"source": "user", "message": "question"},
            {"source": "agent", "model_name": "google/gemini-flash"},
            {"source": "agent", "model_name": "google/gemini-flash"},
            {"source": "agent", "model_name": ""},
        ]
    }
    assert trajectory_model_calls(document) == 2
    path = tmp_path / "agent" / "trajectory.json"
    path.parent.mkdir()
    path.write_text(json.dumps(document))
    assert collect_agent_model_calls(tmp_path) == 2


def test_model_call_evidence_accepts_supported_large_atif(tmp_path: Path) -> None:
    path = tmp_path / "agent" / "trajectory.json"
    path.parent.mkdir()
    path.write_text(
        json.dumps(
            {
                "padding": "x" * (9 * 1024 * 1024),
                "steps": [{"source": "agent", "model_name": "openai/gpt-oss"}],
            }
        )
    )

    assert collect_agent_model_calls(tmp_path) == 1


def test_unknown_usage_proves_nothing() -> None:
    """A harness that does not count tokens must not be read as never calling."""
    assert classify_agent_phase(_result(n_output_tokens=None)) is None
    result = _result()
    del result["agent_result"]["n_cache_tokens"]  # type: ignore[attr-defined]
    assert classify_agent_phase(result) is None
    assert (
        classify_agent_phase({"agent_result": {}, "agent_execution": FINISHED}) is None
    )


def test_a_count_too_large_for_a_float_proves_nothing() -> None:
    """A counter no float can hold is unknown usage, never a crash."""
    assert classify_agent_phase(_result(n_output_tokens=10**1000)) is None


def test_a_recorded_cost_is_a_model_call_whatever_the_counters_say() -> None:
    """Claude Code billed a refused reply and counted no tokens (trial f8adda3f); the
    cost is the agent's total or one model's, and an empty trajectory adds nothing."""
    assert classify_agent_phase(_result(cost_usd=0.039318)) is None
    per_model = _result(model_usage={"claude-sonnet-5-5": {"cost_usd": 0.02}})
    assert classify_agent_phase(per_model) is None
    billed = _result(cost_usd=0.039318)
    assert classify_agent_phase(billed, trajectory_model_calls=0) is None
    failure = classify_agent_phase(billed, gateway_requests=0)
    assert failure is not None and failure.code == AGENT_NO_MODEL_CALLS


@pytest.mark.parametrize(
    "cost",
    [None, 0, 0.0, -0.01, True, "0.04", float("inf"), float("nan"), 10**1000],
)
def test_only_a_positive_finite_cost_is_a_model_call(cost: object) -> None:
    """Nothing billed, or a cost that is no amount, leaves zero counters a failure."""
    for result in (
        _result(cost_usd=cost),
        _result(model_usage={"<synthetic>": {"cost_usd": cost}}),
    ):
        failure = classify_agent_phase(result)
        assert failure is not None and failure.code == AGENT_NO_MODEL_CALLS


def test_a_cost_on_one_step_of_a_refused_trial_is_a_model_call() -> None:
    """A multi-step trial's refusal reads every step's record, so one billed step
    is a model call for the attempt."""
    refused = {"exception_type": "AgentSafetyRefusalError"}
    steps = [_result(), _result(cost_usd=0.01)]
    trial = {"exception_info": refused, "step_results": steps}
    assert classify_agent_phase(trial, graded_error=True) is None
    unbilled = {"exception_info": refused, "step_results": [_result(), _result()]}
    failure = classify_agent_phase(unbilled, graded_error=True)
    assert failure is not None and failure.code == AGENT_NO_MODEL_CALLS


def test_an_unfinished_phase_or_a_harbor_exception_is_left_to_its_own_path() -> None:
    running = _result()
    running["agent_execution"] = {
        "started_at": "2026-09-03T17:32:58Z",
        "finished_at": None,
    }
    assert classify_agent_phase(running) is None
    raised = _result()
    raised["exception_info"] = {"exception_type": "RewardFileNotFoundError"}
    assert classify_agent_phase(raised) is None


def test_final_message_is_the_last_step_text_bounded(tmp_path: Path) -> None:
    document = {
        "steps": [
            {"step_id": 1, "source": "user", "message": "task"},
            {
                "step_id": 2,
                "source": "agent",
                "message": "  Network error:\n could not connect  ",
            },
            {"step_id": 3, "source": "agent", "message": ""},
        ]
    }
    assert trajectory_final_message(document) == "Network error: could not connect"
    long = {"steps": [{"message": "x" * 900}]}
    assert len(trajectory_final_message(long) or "") == 500
    assert trajectory_final_message({"steps": "nope"}) is None
    (tmp_path / "agent").mkdir()
    (tmp_path / "agent" / "trajectory.json").write_text(json.dumps(document))
    assert collect_agent_final_message(tmp_path) == "Network error: could not connect"
    assert collect_agent_final_message(tmp_path / "missing") is None


def test_invalid_utf8_in_the_trajectory_artifact_is_tolerated(tmp_path: Path) -> None:
    """The trajectory file is an optional display artifact; corrupt bytes must
    not abort ingest of an otherwise-complete result (166)."""
    (tmp_path / "agent").mkdir()
    (tmp_path / "agent" / "trajectory.json").write_bytes(b"\xff\xfe not utf8")
    assert collect_agent_final_message(tmp_path) is None


NOT_SCORED_CODEX = (
    "[verifier] seeded codex login cache from CODEX_AUTH_JSON\n"
    "  | ValueError: Agent CLI 'codex' exited with code 1: Reading stdin...\n"
    "  | 2026-09-03T21:04:02Z ERROR codex_login::auth::manager: "
    "Failed to refresh token: 401 Unauthorized: {\n"
    "  | ERROR: Your access token could not be refreshed. "
    "Please log out and sign in again.\n"
    "  +------------------------------------\n"
    "[verifier] NOT SCORED: rewardkit exited 1\n"
)


def test_a_judge_refused_for_credentials_fails_the_verifier_phase() -> None:
    from ge_core.harbor.attempt_outcome import (
        JUDGE_CREDENTIAL_UNUSABLE,
        classify_verifier_phase,
    )

    failure = classify_verifier_phase({"verifier_result": None}, NOT_SCORED_CODEX)
    assert failure is not None
    assert failure.phase == "verifier"
    assert failure.code == JUDGE_CREDENTIAL_UNUSABLE
    assert failure.retryable is False
    assert "access token could not be refreshed" in (failure.message or "")


def test_not_scored_without_a_judge_auth_error_is_a_retryable_verifier_failure() -> (
    None
):
    from ge_core.harbor.attempt_outcome import (
        VERIFIER_NOT_SCORED,
        classify_verifier_phase,
    )

    stdout = (
        "[verifier] building evidence set\n[verifier] NOT SCORED: rewardkit exited 1\n"
    )
    failure = classify_verifier_phase({"verifier_result": None}, stdout)
    assert failure is not None
    assert failure.code == VERIFIER_NOT_SCORED
    assert failure.retryable is True
    assert failure.message == "[verifier] NOT SCORED: rewardkit exited 1"


def test_a_scored_verifier_or_a_clean_stdout_is_not_a_failure() -> None:
    from ge_core.harbor.attempt_outcome import classify_verifier_phase

    scored = {"verifier_result": {"rewards": {"reward": 0.0}}}
    assert classify_verifier_phase(scored, NOT_SCORED_CODEX) is None
    assert classify_verifier_phase({"verifier_result": None}, "mean_score 0.0") is None
    assert classify_verifier_phase({"verifier_result": None}, None) is None


_ARG_LIMIT = "LLM grading failed: [Errno 7] Argument list too long: 'claude'"
_BAD_SHAPE = (
    "LLM grading failed: judge CLI 'claude-code' returned an unexpected shape: "
    '{"duration_api_ms":31531,"stop_reason":"end_turn"'
)


def _apex_details(
    *results: tuple[float, str, str],
    run_status: str | None = None,
    statusless: bool = False,
) -> dict[str, Any]:
    """`grade_details.json` from `apex-agents-v1.1-grader:0.1.0` as ingest reads it:
    results are (score, status, message); a crashed one makes the run `error`."""
    from ge_core.harbor.verifier_details import VERIFIER_DETAIL_FORMATS

    crashed = any(status == "error" for _, status, _ in results)
    document = {
        "grading_run_id": "gr_task_d4497b80bc014c59b787f7fcee6ab1c0",
        "grading_run_status": run_status or ("error" if crashed else "completed"),
        "verifier_results": [
            {
                "verifier_id": f"ver_{index}",
                "verifier_version": 1,
                "score": score,
                "verifier_result_values": {"verifier_crashed": True}
                if status == "error"
                else {"judge_grade": "pass", "grade_rationale": "## Evidence"},
                "status": status,
                "message": message,
            }
            for index, (score, status, message) in enumerate(results)
        ],
        "scoring_results": {
            "final_score": 0.0,
            "scoring_method_result_values": {"error": "Cannot compute score"},
        },
    }
    if statusless:
        del document["grading_run_status"]
    row = next(r for r in VERIFIER_DETAIL_FORMATS if r.filename == "grade_details.json")
    return row.convert(document, None)


def test_a_grader_that_crashed_on_every_check_did_not_score_the_attempt() -> None:
    """Issue 1545, trial 0018d0bb: four checks crashed, the grader wrote 0.0 and it
    was stored as a scored zero. Red before: no such classifier."""
    from ge_core.harbor.attempt_outcome import classify_grader_refusal

    failure = classify_grader_refusal(_apex_details(*[(0.0, "error", _ARG_LIMIT)] * 4))

    assert failure is not None
    assert (failure.phase, failure.code, failure.retryable) == (
        "verifier",
        VERIFIER_NOT_SCORED,
        True,
    )
    assert failure.message == f"4 of 4 checks errored: {_ARG_LIMIT}"


def test_one_crashed_check_among_passes_fails_the_attempt_too() -> None:
    """Trial 0fc44674: 5 of 6 checks passed, one judge reply had an unexpected shape,
    and the runner returned 0.0 for the trial."""
    from ge_core.harbor.attempt_outcome import classify_grader_refusal

    details = _apex_details(
        (1.0, "ok", ""), (1.0, "ok", ""), (0.0, "error", _BAD_SHAPE), (1.0, "ok", "")
    )
    failure = classify_grader_refusal(details)

    assert failure is not None
    assert failure.code == VERIFIER_NOT_SCORED
    assert (failure.message or "").startswith(
        "1 of 4 checks errored: LLM grading failed: judge CLI 'claude-code'"
    )


def test_a_run_the_grader_did_not_complete_fails_without_a_crashed_check() -> None:
    """The runner's own status is read too, its scoring error naming why."""
    from ge_core.harbor.attempt_outcome import classify_grader_refusal

    details = _apex_details((0.0, "ok", ""), run_status="error")
    failure = classify_grader_refusal(details)

    assert failure is not None
    assert failure.message == "Cannot compute score"


def test_details_with_no_run_status_keep_their_score() -> None:
    """Review (PR 1846): older grader files carry no `grading_run_status`, so even a
    crashed check leaves their score usable. Red if a missing status refuses."""
    from ge_core.harbor.attempt_outcome import classify_grader_refusal

    details = _apex_details(
        (1.0, "ok", ""), (0.0, "error", _ARG_LIMIT), statusless=True
    )

    assert classify_grader_refusal(details) is None


def test_a_crashed_check_in_a_step_names_the_failure() -> None:
    """Steps merge under `<step>/<dimension>`; the rule reads every dimension."""
    from ge_core.harbor.attempt_outcome import classify_grader_refusal
    from ge_core.harbor.reward_details import merge_reward_detail_document

    details: dict[str, object] = {"reward": {"score": 1.0, "criteria": []}}
    merge_reward_detail_document(
        details, _apex_details((0.0, "error", _ARG_LIMIT)), "research"
    )

    failure = classify_grader_refusal(details)
    assert failure is not None
    assert failure.message == f"1 of 1 checks errored: {_ARG_LIMIT}"


def test_a_root_dimension_is_not_mistaken_for_a_step() -> None:
    """Root dimensions keep their own names; only a merged `<step>/` key is a step."""
    from ge_core.harbor.attempt_outcome import classify_grader_refusal

    failure = classify_grader_refusal(
        {"quality/score": {"unscored": f"1 of 1 checks errored: {_ARG_LIMIT}"}}
    )

    assert failure is not None
    assert failure.message == f"1 of 1 checks errored: {_ARG_LIMIT}"


def test_a_grader_that_judged_every_check_or_scored_by_its_own_rule_counts() -> None:
    """A completed run keeps its score, a zero included. RewardKit records a timed-out
    judge as an errored 0.0 and still scores the reward, its own rule (451)."""
    from ge_core.harbor.attempt_outcome import classify_grader_refusal

    assert (
        classify_grader_refusal(_apex_details((0.0, "ok", ""), (1.0, "ok", ""))) is None
    )
    assert classify_grader_refusal(None) is None
    assert classify_grader_refusal({}) is None
    rewardkit = {
        "reward": {
            "score": 0.5,
            "criteria": [
                {"name": "a", "value": 1.0},
                {"name": "b", "value": 0.0, "error": "judge timed out after 300s"},
            ],
        }
    }
    assert classify_grader_refusal(rewardkit) is None
    blank = {"reward": {"score": 0.0, "criteria": [], "unscored": "  "}}
    assert classify_grader_refusal(blank) is None


def test_a_completed_run_with_one_crashed_check_keeps_its_score() -> None:
    """Review (1545): the runner's own status, not a crashed check, says it did not
    score. Red before: a `completed` run with one errored check was failed."""
    from ge_core.harbor.attempt_outcome import classify_grader_refusal

    details = _apex_details(
        (1.0, "ok", ""), (0.0, "error", _BAD_SHAPE), run_status="completed"
    )

    assert classify_grader_refusal(details) is None


def test_verifier_stdout_is_read_from_the_trial_directory(tmp_path) -> None:
    from ge_core.harbor.attempt_outcome import collect_verifier_stdout

    assert collect_verifier_stdout(tmp_path) is None
    (tmp_path / "verifier").mkdir()
    (tmp_path / "verifier" / "test-stdout.txt").write_text(NOT_SCORED_CODEX)
    assert (collect_verifier_stdout(tmp_path) or "").endswith("rewardkit exited 1\n")


def test_the_gateway_request_count_outranks_harbor_counters() -> None:
    from ge_core.harbor.attempt_outcome import classify_agent_phase

    finished = {"agent_execution": {"finished_at": "2026-09-03T21:00:00Z"}}
    zero_counters = {
        **finished,
        "agent_result": {
            "n_input_tokens": 0,
            "n_cache_tokens": 0,
            "n_output_tokens": 0,
        },
    }
    # goose reports zero usage even after 29 real calls: the gateway says otherwise.
    assert classify_agent_phase(zero_counters, gateway_requests=29) is None
    # Harbor counters missing, the gateway saw nothing: still a failed attempt.
    unknown_counters = {**finished, "agent_result": {}}
    failure = classify_agent_phase(unknown_counters, gateway_requests=0)
    assert failure is not None and failure.code == "agent_no_model_calls"
    # No gateway evidence: the counter rule stands on its own.
    assert classify_agent_phase(unknown_counters) is None
    assert classify_agent_phase(zero_counters) is not None


def test_an_agent_vm_that_could_not_pull_its_image_fails_the_agent_phase() -> None:
    from ge_core.harbor.attempt_outcome import (
        ENVIRONMENT_IMAGE_UNAVAILABLE,
        classify_agent_record,
    )

    record = {
        "exception_info": {
            "exception_type": "RuntimeError",
            "exception_message": (
                "Docker compose command failed for environment world-9-task-26.\\n"
                " Image apex-accounting-env:0.1.0 Error pull access denied for "
                "apex-accounting-env, repository does not exist"
            ),
        }
    }
    failure = classify_agent_record(record)
    assert failure is not None
    assert (failure.phase, failure.code, failure.retryable) == (
        "agent",
        ENVIRONMENT_IMAGE_UNAVAILABLE,
        False,
    )
    assert "pull access denied" in (failure.message or "")


def test_any_other_agent_record_exception_is_a_retryable_agent_failure() -> None:
    from ge_core.harbor.attempt_outcome import (
        AGENT_ENVIRONMENT_ERROR,
        classify_agent_record,
    )

    record = {
        "exception_info": {"exception_type": "TimeoutError", "exception_message": "x"}
    }
    failure = classify_agent_record(record)
    assert failure is not None
    assert (failure.code, failure.retryable) == (AGENT_ENVIRONMENT_ERROR, True)
    assert failure.message == "TimeoutError: x"
    assert classify_agent_record({"exception_info": None}) is None
    assert classify_agent_record(None) is None


@pytest.mark.parametrize(
    ("exception_type", "reason"),
    [
        ("ApiOverloadedError", "provider_unavailable"),
        ("ApiInternalServerError", "provider_unavailable"),
        ("ApiConnectionClosedError", "provider_unavailable"),
        ("ApiResponseStalledError", "provider_unavailable"),
    ],
)
def test_a_provider_api_error_names_a_reason_retried_automatically(
    exception_type, reason
) -> None:
    """xAI's HTTP 525 ended job 1f3e454a after 20 model calls (2026-11-09)."""
    from ge_core.harbor.attempt_outcome import classify_agent_record
    from ge_core.retry_policy import retry_policy_row

    message = (
        'Command failed (exit 1): export PATH="$HOME/.grok/bin:$PATH" ... '
        'Error: Internal error: {\n  "message": "API error (status 525 <unknown '
        'status code>): Secure connection to Grok failed. (HTTP 525).",\n'
        '  "http_status": 525\n}\n\nstderr: None'
    )
    record = {
        "exception_info": {
            "exception_type": exception_type,
            "exception_message": message,
        }
    }
    failure = classify_agent_record(record)
    assert failure is not None
    assert (failure.phase, failure.code, failure.retryable) == ("agent", reason, True)
    assert (failure.message or "").startswith(f"{exception_type}: Command failed")
    row = retry_policy_row(failure.code, failure.phase)
    assert row is not None and row.automatic


@pytest.mark.parametrize(
    "exception_type",
    [
        "UnknownApiError",
        "ApiUsageLimitError",
        "ApiRateLimitError",
        "NetworkConnectionError",
    ],
)
def test_an_unclassified_or_lasting_api_error_stays_an_environment_error(
    exception_type,
) -> None:
    """Only Harbor's transient provider types retry; quotas (Harbor files Antigravity's
    as rate limits) and unknown errors do not."""
    from ge_core.harbor.attempt_outcome import (
        AGENT_ENVIRONMENT_ERROR,
        classify_agent_record,
    )

    record = {
        "exception_info": {"exception_type": exception_type, "exception_message": "x"}
    }
    failure = classify_agent_record(record)
    assert failure is not None and failure.code == AGENT_ENVIRONMENT_ERROR


def test_stream_cuts_auto_retry_while_usage_limits_stay_manual() -> None:
    """Stream cuts map to auto-retried `provider_unavailable` (including after output),
    whereas Claude usage limits stay manual-only `agent_environment_error`."""
    from ge_core.harbor.attempt_outcome import (
        AGENT_ENVIRONMENT_ERROR,
        PROVIDER_UNAVAILABLE,
        classify_agent_record,
    )
    from ge_core.retry_policy import retries_automatically, retry_policy_row

    cut = classify_agent_record(
        {
            "exception_info": {
                "exception_type": "ApiConnectionClosedError",
                "exception_message": "Command failed (exit 1): codex",
            }
        }
    )
    assert cut is not None
    assert (cut.phase, cut.code, cut.retryable) == ("agent", PROVIDER_UNAVAILABLE, True)
    assert retries_automatically(cut.code, cut.phase)
    row = retry_policy_row(cut.code, cut.phase)
    assert row is not None and row.after_trial

    limit = classify_agent_record(
        {
            "exception_info": {
                "exception_type": "ApiUsageLimitError",
                "exception_message": "Command failed (exit 1): claude",
            }
        }
    )
    assert limit is not None
    assert (limit.phase, limit.code, limit.retryable) == (
        "agent",
        AGENT_ENVIRONMENT_ERROR,
        True,
    )
    assert not retries_automatically(limit.code, limit.phase)


def test_a_verifier_that_never_judged_names_the_zero_as_no_answer() -> None:
    from ge_core.harbor.attempt_outcome import NO_ANSWER, classify_score_reason

    details = {
        "mean_score": {
            "score": 0.0,
            "kind": "deterministic",
            "criteria": [],
            "note": "no agent output; judge not invoked",
        }
    }
    assert classify_score_reason(details) == NO_ANSWER


def test_a_judged_zero_or_a_programmatic_total_has_no_score_reason() -> None:
    from ge_core.harbor.attempt_outcome import classify_score_reason

    judged = {"mean_score": {"score": 0.0, "criteria": [{"id": "c1", "value": 0}]}}
    programmatic = {"tests": {"score": 0.0, "kind": "programmatic", "criteria": []}}
    assert classify_score_reason(judged) is None
    assert classify_score_reason(programmatic) is None
    assert classify_score_reason(None) is None
    assert classify_score_reason({}) is None


def test_a_nonzero_score_with_the_not_judged_note_has_no_score_reason() -> None:
    from ge_core.harbor.attempt_outcome import NO_ANSWER, classify_score_reason

    nonzero = {
        "mean_score": {
            "score": 0.7,
            "criteria": [],
            "note": "no agent output; judge not invoked",
        }
    }
    zero = {
        "mean_score": {
            "score": 0.0,
            "criteria": [],
            "note": "no agent output; judge not invoked",
        }
    }
    assert classify_score_reason(nonzero) is None
    assert classify_score_reason(zero) == NO_ANSWER


@pytest.mark.parametrize("score", [None, False, True, "0", float("nan"), float("inf")])
def test_no_answer_requires_an_explicit_numeric_zero(score) -> None:
    from ge_core.harbor.attempt_outcome import classify_score_reason

    assert (
        classify_score_reason(
            {"empty": {"score": score, "criteria": [], "note": "judge not invoked"}}
        )
        is None
    )


@pytest.mark.parametrize(
    "scored", [{"score": 0.7, "criteria": []}, {"score": 0, "criteria": [{"value": 0}]}]
)
def test_a_mixed_grade_is_not_a_trial_level_no_answer(scored) -> None:
    from ge_core.harbor.attempt_outcome import classify_score_reason

    assert (
        classify_score_reason(
            {
                "empty": {"score": 0, "criteria": [], "note": "judge not invoked"},
                "scored": scored,
            }
        )
        is None
    )


@pytest.mark.parametrize(
    "note", [{"error": "judge not invoked"}, ["judge not invoked"], None, False, 0]
)
def test_no_answer_requires_a_string_note(note):
    from ge_core.harbor.attempt_outcome import classify_score_reason

    assert (
        classify_score_reason(
            {"mean_score": {"score": 0, "criteria": [], "note": note}}
        )
        is None
    )


def test_task_build_failure_is_unscored_and_not_automatically_retried():
    from ge_core.harbor.attempt_outcome import (
        classify_agent_record,
        classify_verifier_phase,
    )

    def record(role):
        return {
            "exception_info": {
                "exception_type": "TaskImageBuildError",
                "exception_message": f"{role}: build failed",
            }
        }

    agent = classify_agent_record(record("environment"))
    verifier = classify_verifier_phase(record("tests"), None)
    assert agent.code == verifier.code == "task_image_build_failed"
    assert agent.phase == "agent" and verifier.phase == "verifier"
    assert not agent.retryable and not verifier.retryable
    assert classify_verifier_phase(record("environment"), None) is None


# Verbatim tail of a real gcpbatch grader's verifier/test-stdout.txt
# (job fc49424d, 2026-09-15): the apex task template's test.sh prints the
# `[verifier] NOT SCORED` line after RewardKit's codex judge exits 1.
NOT_SCORED_MODEL_REFUSED = (
    "[verifier] seeded codex login cache from CODEX_AUTH_JSON\n"
    "[verifier] grading\n"
    "    | ValueError: Agent CLI 'codex' exited with code 1: "
    "Reading additional input from stdin...\n"
    "    | model: gpt-5.4-mini\n"
    '    | ERROR: {"type":"error","status":400,"error":{"type":'
    '"invalid_request_error","message":"The \'gpt-5.4-mini\' model is not '
    'supported when using Codex with a ChatGPT account."}}\n'
    "    +------------------------------------\n"
    "[verifier] NOT SCORED: rewardkit exited 1\n"
)


def test_a_judge_model_the_credential_cannot_use_is_not_retryable_as_is() -> None:
    from ge_core.harbor.attempt_outcome import (
        JUDGE_MODEL_UNSUPPORTED,
        classify_verifier_phase,
    )

    failure = classify_verifier_phase(
        {"verifier_result": None}, NOT_SCORED_MODEL_REFUSED
    )
    assert failure is not None
    assert failure.phase == "verifier"
    assert failure.code == JUDGE_MODEL_UNSUPPORTED
    assert failure.retryable is False
    assert "gpt-5.4-mini' model is not supported" in (failure.message or "")


def test_a_batch_grader_attestation_carries_the_verifier_detail_when_present() -> None:
    from ge_core.harbor.attempt_outcome import (
        JUDGE_MODEL_UNSUPPORTED,
        VERIFIER_NOT_SCORED,
        classify_grader_attestation,
    )

    detailed = classify_grader_attestation(
        "batch_grader_incomplete", verifier_stdout=NOT_SCORED_MODEL_REFUSED
    )
    assert detailed is not None
    assert detailed.code == JUDGE_MODEL_UNSUPPORTED
    assert detailed.retryable is False
    assert "gpt-5.4-mini' model is not supported" in (detailed.message or "")

    bare = classify_grader_attestation("batch_grader_incomplete", verifier_stdout=None)
    assert bare is not None
    assert bare.code == VERIFIER_NOT_SCORED
    assert bare.message == "batch grader did not score"
    assert classify_grader_attestation("something_else", verifier_stdout=None) is None


def test_typed_call_count_pins_the_exact_bounded_atif_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both trajectory readers pin bounded ATIF bytes and refuse over-cap payloads."""
    import hashlib

    from ge_core.harbor import attempt_outcome

    agent = tmp_path / "agent"
    agent.mkdir()
    path = agent / "trajectory.json"
    payload = b'{"steps":[{"source":"agent","model_name":"model","message":"done"}]}'
    path.write_bytes(payload)
    assert attempt_outcome.collect_agent_final_message(tmp_path) == "done"
    assert attempt_outcome.collect_agent_model_call_evidence(tmp_path) == (
        1,
        "sha256:" + hashlib.sha256(payload).hexdigest(),
    )
    monkeypatch.setattr(attempt_outcome, "_MAX_TRAJECTORY_BYTES", len(payload) - 1)
    assert attempt_outcome.collect_agent_final_message(tmp_path) is None
    assert attempt_outcome.collect_agent_model_call_evidence(tmp_path) == (None, None)


def test_trajectory_readers_refuse_trajectories_over_64_mib() -> None:
    """Both trajectory readers refuse a >64 MiB ATIF file on LazyFiles."""
    import io

    from ge_core.harbor import attempt_outcome
    from ge_core.layer_manifest import LayerEntry
    from ge_core.task_tree import LazyFiles, ManifestTree

    prefix = b'{"steps":[{"source":"agent","model_name":"model","message":"done"}]}'
    cap = 64 * 1024 * 1024
    total_size = cap + 1024 * 1024
    reads: list[int] = []

    class _OverCapStream(io.RawIOBase):
        """Serve a valid JSON prefix followed by spaces without preallocating it."""

        def __init__(self) -> None:
            """Start streaming from byte zero."""
            self._pos = 0

        def readable(self) -> bool:
            """Report this stream as readable."""
            return True

        def readinto(self, buffer: Any) -> int:
            """Fill *buffer* with prefix bytes then trailing spaces."""
            remaining = total_size - self._pos
            if remaining <= 0:
                return 0
            n = min(len(buffer), remaining)
            out = bytearray(b" " * n)
            if self._pos < len(prefix):
                take = min(n, len(prefix) - self._pos)
                out[:take] = prefix[self._pos : self._pos + take]
            buffer[:n] = out
            self._pos += n
            reads[-1] += n
            return n

    class Store:
        """Serve the over-64-MiB trajectory stream."""

        def open_reader(self, digest: str, *, expected_size: int) -> io.RawIOBase:
            """Open a fresh counting stream over the oversized trajectory."""
            reads.append(0)
            return _OverCapStream()

    entry = LayerEntry(
        path="agent/trajectory.json",
        digest="sha256:" + "0" * 64,
        size=total_size,
    )
    tree = ManifestTree(
        (LayerEntry(path="agent", directory=True), entry),
        LazyFiles({entry.path: (Store(), entry)}, max_read=None, budget=0),  # type: ignore[dict-item]
    )
    assert attempt_outcome.collect_agent_final_message(tree.root) is None
    assert attempt_outcome.collect_agent_model_call_evidence(tree.root) == (None, None)
    assert reads == []


def test_generic_typed_call_reader_refuses_symlinked_trajectory(tmp_path):
    """Refuse symlinked agent/trajectory.json rather than following it off-tree."""
    from ge_core.harbor.attempt_outcome import collect_agent_model_calls

    (tmp_path / "agent").mkdir()
    target = tmp_path / "original.json"
    target.write_text('{"steps":[{"source":"agent","model_name":"model"}]}')
    (tmp_path / "agent/trajectory.json").symlink_to(target)
    assert collect_agent_model_calls(tmp_path) is None


@pytest.mark.parametrize("score", [0.0, 0.5])
def test_graded_timeout_requires_finished_error_free_grading(score):
    """Typed timeout acceptance requires a real finite grade and finished trial."""
    from ge_core.harbor.attempt_outcome import graded_agent_error

    payload = {
        "finished_at": FINISHED["finished_at"],
        "exception_info": {"exception_type": "AgentTimeoutError"},
        "verifier_result": {"rewards": {"reward": score}},
    }
    assert graded_agent_error(payload)
    assert not graded_agent_error(
        payload, reward_errors={"criterion": {"status": "errored"}}
    )
    payload["finished_at"] = None
    assert not graded_agent_error(payload)


@pytest.mark.parametrize(
    "verifier_result", [None, {}, {"rewards": None}, {"rewards": {}}]
)
@pytest.mark.parametrize("kind", _BUDGET_ERRORS)
def test_a_budget_error_with_no_reward_is_ungraded_and_reads_as_zero(
    kind: str, verifier_result: dict | None
) -> None:
    """Each exhausted budget scores zero after a verifier ran without a reward."""
    from ge_core.harbor.attempt_outcome import (
        graded_agent_error,
        ungraded_agent_error,
        zero_reward_view,
    )

    payload = {
        "finished_at": FINISHED["finished_at"],
        "exception_info": {"exception_type": kind},
        "verifier_result": verifier_result,
        "verifier": {
            "started_at": "2026-10-08T13:29:57Z",
            "finished_at": "2026-10-08T13:30:06Z",
        },
    }
    assert ungraded_agent_error(payload)
    view = zero_reward_view(payload)
    assert view["verifier_result"]["rewards"] == {"reward": 0.0}
    assert graded_agent_error(view)
    assert payload["verifier_result"] == verifier_result


@pytest.mark.parametrize(
    "change",
    [
        {"verifier_result": {"rewards": {"reward": 0.5}}},
        {"verifier_result": {"rewards": {"reward": None}}},
        {"exception_info": {"exception_type": "RewardFileNotFoundError"}},
        {"exception_info": None},
        {"finished_at": None},
        {"verifier": None},
        {"verifier": {"started_at": None, "finished_at": None}},
        {"step_results": [{"verifier_result": {"rewards": {"reward": 0.5}}}]},
        {"step_results": [{"exception_info": {"exception_type": "CancelledError"}}]},
    ],
)
@pytest.mark.parametrize("kind", ("AgentTimeoutError", "OutputTokenExceededError"))
def test_budget_zero_requires_a_finished_rewardless_grade(
    kind: str, change: dict
) -> None:
    """Any reward, other exception, or missing completion blocks a synthetic zero."""
    from ge_core.harbor.attempt_outcome import ungraded_agent_error

    payload = {
        "finished_at": FINISHED["finished_at"],
        "exception_info": {"exception_type": kind},
        "verifier_result": None,
        "verifier": {
            "started_at": "2026-10-08T13:29:57Z",
            "finished_at": "2026-10-08T13:30:06Z",
        },
        **change,
    }
    assert not ungraded_agent_error(payload)


def test_a_step_verifier_that_started_counts_for_a_multi_step_timeout():
    """A multi-step trial's verifier timing lives on its steps."""
    from ge_core.harbor.attempt_outcome import ungraded_agent_error

    payload = {
        "finished_at": FINISHED["finished_at"],
        "exception_info": {"exception_type": "AgentTimeoutError"},
        "verifier_result": None,
        "step_results": [
            {
                "verifier": {"started_at": "2026-10-08T13:29:57Z"},
                "verifier_result": None,
            }
        ],
    }
    assert ungraded_agent_error(payload)


@pytest.mark.parametrize("kind", _BUDGET_ERRORS[1:])
def test_mixed_budget_errors_use_the_budget_zero_marker(kind: str) -> None:
    """A timeout beside another exhausted budget stays out of timeout-only counts."""
    from ge_core.harbor.attempt_outcome import BUDGET_ZERO_KEY, budget_zero_key

    payload = {
        "finished_at": FINISHED["finished_at"],
        "exception_info": {"exception_type": "AgentTimeoutError"},
        "step_results": [
            {
                "exception_info": {"exception_type": kind},
                "verifier": {"started_at": FINISHED["started_at"]},
            }
        ],
    }

    assert budget_zero_key(payload) == BUDGET_ZERO_KEY


@pytest.mark.parametrize(
    ("verifier_result", "scored"),
    [
        ({"rewards": {"reward": 0.5}}, True),
        (None, True),
        ({"rewards": {"x": None}}, False),
    ],
)
def test_scored_agent_timeout_reads_a_rewardless_timeout_as_graded(
    verifier_result, scored
):
    """Every caller asks one question: graded on its rewards, or on the timeout's 0."""
    from ge_core.harbor.attempt_outcome import scored_agent_error

    payload = {
        "finished_at": FINISHED["finished_at"],
        "exception_info": {"exception_type": "AgentTimeoutError"},
        "verifier": {"started_at": "2026-10-08T13:29:57Z"},
        "verifier_result": verifier_result,
    }
    assert scored_agent_error(payload) is scored


@pytest.mark.parametrize("kind", ("AgentTimeoutError", "ContextLengthExceededError"))
def test_a_reward_error_keeps_a_budget_error_from_its_zero(kind: str) -> None:
    """An errored judge is a grading failure even when the agent hit a limit."""
    from ge_core.harbor.attempt_outcome import ungraded_agent_error

    payload = {
        "finished_at": FINISHED["finished_at"],
        "exception_info": {"exception_type": kind},
        "verifier_result": None,
        "verifier": {
            "started_at": "2026-10-08T13:29:57Z",
            "finished_at": "2026-10-08T13:30:06Z",
        },
    }
    errors = {"reward": {"status": "errored", "kind": "judge", "error": "down"}}
    assert not ungraded_agent_error(payload, reward_errors=errors)


@pytest.mark.parametrize(
    "value", [True, None, "0", float("nan"), float("inf"), 10**1000]
)
def test_malformed_reward_cannot_clear_agent_timeout(value):
    """Malformed rewards cannot establish successful grading."""
    from ge_core.harbor.attempt_outcome import graded_agent_error

    assert not graded_agent_error(
        {
            "finished_at": FINISHED["finished_at"],
            "exception_info": {"exception_type": "AgentTimeoutError"},
            "verifier_result": {"rewards": {"reward": value}},
        }
    )


@pytest.mark.parametrize("score", [0.0, 0.5])
def test_timeout_accepts_a_superseded_aggregate_reward_error(score):
    """A scored dimension supersedes its valid aggregate error and keeps its grade."""
    from ge_core.harbor.attempt_outcome import graded_agent_error

    payload = {
        "finished_at": FINISHED["finished_at"],
        "exception_info": {"exception_type": "AgentTimeoutError"},
        "verifier_result": {"rewards": {"reward": score}},
    }
    errors = {
        "reward": {
            "status": "errored",
            "kind": "aggregate",
            "error": "aggregate unavailable before final grade",
            "attempts": 0,
        }
    }
    assert graded_agent_error(payload, reward_errors=errors)
    assert payload["verifier_result"]["rewards"]["reward"] == score


@pytest.mark.parametrize(
    "errors",
    [
        {"other": {"status": "errored", "kind": "aggregate", "error": "failed"}},
        {"reward": {"status": "errored", "kind": "verifier", "error": "failed"}},
        {"reward": {"status": "errored", "kind": "llm", "error": "failed"}},
        {"reward": {"status": "errored", "kind": "unknown", "error": "failed"}},
        {"reward": {"status": "scored", "kind": "aggregate", "error": "failed"}},
        {"reward": {"status": "errored", "kind": "aggregate", "error": ""}},
        {
            "reward": {
                "status": "errored",
                "kind": "aggregate",
                "error": "failed",
                "attempts": -1,
            }
        },
        {
            "reward": {
                "status": "errored",
                "kind": "aggregate",
                "error": "failed",
                "attempts": True,
            }
        },
        {"reward": []},
        [],
        {
            "reward": {"status": "errored", "kind": "aggregate", "error": "failed"},
            "criterion": {"status": "errored", "kind": "llm", "error": "failed"},
        },
    ],
)
def test_timeout_preserves_unsuperseded_or_malformed_reward_errors(errors):
    """Only well-formed aggregate errors for an exact scored dimension are neutral."""
    from ge_core.harbor.attempt_outcome import graded_agent_error

    payload = {
        "finished_at": FINISHED["finished_at"],
        "exception_info": {"exception_type": "AgentTimeoutError"},
        "verifier_result": {"rewards": {"reward": 0.0}},
    }
    assert not graded_agent_error(payload, reward_errors=errors)


@pytest.mark.parametrize(
    "steps, agent_record, accepted",
    [
        ([], None, True),
        ([{"exception_info": {"exception_type": "AgentTimeoutError"}}], None, True),
        ([{"exception_info": {"exception_type": "CancelledError"}}], None, False),
        ({}, None, False),
        ([None], None, False),
        ([], {"exception_info": {"exception_type": "RuntimeError"}}, False),
        ([], {"exception_info": {"exception_type": "AgentTimeoutError"}}, True),
    ],
)
def test_timeout_acceptance_checks_every_execution_record(
    steps, agent_record, accepted
):
    """Mixed errors or malformed step evidence cannot become a completed timeout."""
    from ge_core.harbor.attempt_outcome import graded_agent_error

    payload = {
        "finished_at": FINISHED["finished_at"],
        "exception_info": {"exception_type": "AgentTimeoutError"},
        "step_results": steps,
        "verifier_result": {"rewards": {"reward": 0.0}},
    }
    assert graded_agent_error(payload, agent_record=agent_record) is accepted


#: A split run's agent record as the agent VM writes it when codex exits 1 after
#: model calls (sortie, job 763014f3): the grader trial itself carries no exception.
_NON_ZERO_AGENT = {
    "exception_info": {
        "exception_type": "NonZeroAgentExitCodeError",
        "exception_message": "Command failed (exit 1): codex exec ... disconnected",
    },
    "agent_execution": {
        "started_at": "2026-11-02T13:36:36.500470Z",
        "finished_at": "2026-11-02T14:35:37.728209Z",
    },
    "agent_result": {
        "n_input_tokens": 66072,
        "n_cache_tokens": 50048,
        "n_output_tokens": 1291,
    },
}
_SPLIT_GRADE = {
    "finished_at": "2026-11-02T14:35:52.577572Z",
    "exception_info": None,
    "verifier": {
        "started_at": "2026-11-02T14:38:35Z",
        "finished_at": "2026-11-02T14:40:16Z",
    },
    "verifier_result": {
        "rewards": {"reward": 0.0, "l1_pass_rate": 0.375, "l2_pass_rate": 0.0}
    },
}


def test_counted_agent_errors_are_harbors_valid_reward_rows():
    """GE counts exactly the agent errors whose reward Harbor's pinned table counts."""
    from ge_core.harbor.attempt_outcome import GRADED_AGENT_ERROR_TYPES

    assert {
        name for name, row in ERROR_POLICIES.items() if row.has_valid_reward
    } == GRADED_AGENT_ERROR_TYPES
    assert "NonZeroAgentExitCodeError" not in GRADED_AGENT_ERROR_TYPES


#: A split run's agent record when the model refused the task (trial 804d2bd2): the
#: agent ran and called the model, and Harbor labelled the refusal.
_REFUSED_AGENT = {
    **_NON_ZERO_AGENT,
    "exception_info": {
        "exception_type": "AgentSafetyRefusalError",
        "exception_message": "Command failed (exit 1): claude ... refused the request",
    },
}


@pytest.mark.parametrize(
    ("exception_type", "expected"),
    [
        ("AgentSafetyRefusalError", True),
        ("ContentPolicyViolationError", True),
        ("AgentTimeoutError", False),
        ("NonZeroAgentExitCodeError", False),
    ],
)
def test_a_refusal_zero_is_read_from_harbors_table_wherever_it_was_recorded(
    exception_type, expected
):
    """On the trial, the split agent record or a step: Harbor's refusal rows only."""
    from ge_core.harbor.attempt_outcome import refusal_scored_zero

    info = {"exception_type": exception_type, "exception_message": "no"}
    step = {"step_name": "build", "exception_info": info}
    assert refusal_scored_zero({**_SPLIT_GRADE, "exception_info": info}) is expected
    agent_record = {**_NON_ZERO_AGENT, "exception_info": info}
    assert refusal_scored_zero(_SPLIT_GRADE, agent_record=agent_record) is expected
    assert refusal_scored_zero({**_SPLIT_GRADE, "step_results": [step]}) is expected
    assert not refusal_scored_zero(_SPLIT_GRADE)


def test_a_refusal_beside_an_error_harbor_does_not_count_is_no_refusal_zero():
    """Review (headless): a refusal and a non-zero exit fail the attempt, so a caller
    without ingest's `scored_error` check never labels it a scored refusal."""
    from ge_core.harbor.attempt_outcome import refusal_scored_zero

    refusal = _REFUSED_AGENT["exception_info"]
    step = {"step_name": "build", "exception_info": _NON_ZERO_AGENT["exception_info"]}
    assert not refusal_scored_zero(
        {**_SPLIT_GRADE, "exception_info": refusal, "step_results": [step]}
    )


def test_a_refusal_graded_above_zero_names_no_refusal():
    """A refusal the verifier graded on an earlier pin keeps its grade, not a reason."""
    from ge_core.harbor.attempt_outcome import refusal_scored_zero

    graded = {
        **_SPLIT_GRADE,
        "exception_info": _REFUSED_AGENT["exception_info"],
        "verifier_result": {"rewards": {"reward": 0.5}},
    }
    assert not refusal_scored_zero(graded)


def test_a_split_agent_refusal_with_a_reward_counts():
    """Harbor counts a refusal's reward, so the grader's 0.0 is the attempt's score."""
    from ge_core.harbor.attempt_outcome import graded_agent_error, scored_agent_error

    assert graded_agent_error(_SPLIT_GRADE, agent_record=_REFUSED_AGENT)
    assert scored_agent_error(_SPLIT_GRADE, agent_record=_REFUSED_AGENT)


@pytest.mark.parametrize(
    "exception_type",
    sorted(name for name, row in ERROR_POLICIES.items() if row.has_valid_reward),
)
def test_every_valid_reward_harbor_error_counts(exception_type):
    """Every row whose reward Harbor counts is counted on a one-machine trial."""
    from ge_core.harbor.attempt_outcome import graded_agent_error

    trial = {
        **_SPLIT_GRADE,
        **_NON_ZERO_AGENT,
        "exception_info": {"exception_type": exception_type},
    }
    assert graded_agent_error(trial)


#: A split agent record whose CLI exited after the task was done (trial 3e8b8798): the
#: account's 5-hour limit stopped claude-code after 23 turns, and the grader gave 0.998.
_EXIT_AFTER_WORK = {
    **_NON_ZERO_AGENT,
    "exception_info": {
        "exception_type": "NonZeroAgentExitCodeError",
        "exception_message": (
            'Command failed (exit 1): claude --verbose ... stdout: {"num_turns":23,'
            '"api_error_status":429,"api_error":"usage_limit_reached","result":'
            '"You\'ve hit your 5-hour limit"} stderr: None'
        ),
    },
}


def test_a_split_exit_after_work_is_not_scored():
    """At the pin a non-zero exit's reward does not count, however much work it left."""
    from ge_core.harbor.attempt_outcome import graded_agent_error, scored_agent_error

    finished = {**_SPLIT_GRADE, "verifier_result": {"rewards": {"reward": 0.998}}}
    assert not graded_agent_error(finished, agent_record=_EXIT_AFTER_WORK)
    assert not scored_agent_error(finished, agent_record=_EXIT_AFTER_WORK)
    assert not graded_agent_error({**finished, **_EXIT_AFTER_WORK})


#: Agent records of non-zero exits Harbor raised before any model call: an install that
#: failed in setup (job 5834e291) and a run whose binary was missing (job dabb9cd2).
_SETUP_EXIT = {
    "exception_info": {
        "exception_type": "NonZeroAgentExitCodeError",
        "exception_message": "Command failed (exit 100): apt-get update",
    },
    "agent_setup": {
        "started_at": "2026-11-02T00:17:24.894644Z",
        "finished_at": "2026-11-02T00:18:33.273279Z",
    },
    "agent_execution": None,
    "agent_result": None,
}
_UNMETERED_EXIT = {
    "exception_info": {
        "exception_type": "NonZeroAgentExitCodeError",
        "exception_message": "Command failed (exit 127): $HOME/.local/bin/agy",
    },
    "agent_execution": {
        "started_at": "2026-10-31T08:58:49.145051Z",
        "finished_at": "2026-10-31T09:05:53.096589Z",
    },
    "agent_result": {
        "n_input_tokens": None,
        "n_cache_tokens": None,
        "n_output_tokens": None,
        "cost_usd": None,
    },
}


def test_a_non_zero_exit_raised_in_agent_setup_is_not_graded():
    """Harbor grades only errors raised while the agent runs (`_run_agent`); an install
    that exited non-zero in setup ended the trial before any verification."""
    from ge_core.harbor.attempt_outcome import graded_agent_error, scored_agent_error

    assert not graded_agent_error(_SPLIT_GRADE, agent_record=_SETUP_EXIT)
    assert not scored_agent_error(
        {**_SPLIT_GRADE, "verifier_result": None}, agent_record=_SETUP_EXIT
    )


#: The principal's case (job 33c75f86, 2026-11-14): the claude-code install exited
#: non-zero in agent setup, so the agent never ran; the stored message, trimmed.
EACCES_INSTALL_EXIT = (
    "NonZeroAgentExitCodeError: Command failed (exit 1): set -euo pipefail; if command"
    " -v apk &> /dev/null; then npm install -g @anthropic-ai/claude-code@2.1.322; else"
    " cur … claude --version stdout: Setting up Claude Code... Installing Claude Code"
    " native build 2.1.322... ✘ Installation failed EACCES: permission denied, mkdir"
    " '/var/lib/claude' stderr: None"
)
_EACCES_INSTALL_AGENT = {
    **_SETUP_EXIT,
    "exception_info": {
        "exception_type": "NonZeroAgentExitCodeError",
        "exception_message": EACCES_INSTALL_EXIT.split(": ", 1)[1],
    },
}


@pytest.mark.parametrize(
    "trial, agent_record",
    [
        # Split: the grader VM graded anyway and wrote 0.0 beside the agent record.
        (_SPLIT_GRADE, _EACCES_INSTALL_AGENT),
        # One machine: Harbor skips the agent and the verifier after a setup failure.
        (
            {
                **_SPLIT_GRADE,
                **_EACCES_INSTALL_AGENT,
                "verifier": None,
                "verifier_result": None,
            },
            None,
        ),
    ],
)
def test_an_install_exit_never_scores(trial, agent_record):
    """An install that failed in setup is an input error: never a score and never a 0,
    on either lane, and the attempt stays a retryable environment failure."""
    from ge_core.harbor.attempt_outcome import (
        classify_agent_record,
        graded_agent_error,
        scored_agent_error,
        ungraded_agent_error,
    )

    for counts in (graded_agent_error, ungraded_agent_error, scored_agent_error):
        assert not counts(trial, agent_record=agent_record)
    failure = classify_agent_record(agent_record or trial)
    assert failure is not None
    assert (failure.code, failure.retryable) == (AGENT_ENVIRONMENT_ERROR, True)


def test_a_non_zero_exit_with_no_recorded_model_call_is_not_graded():
    """A run that exited before calling a model (a missing binary) is not graded."""
    from ge_core.harbor.attempt_outcome import graded_agent_error

    assert not graded_agent_error(_SPLIT_GRADE, agent_record=_UNMETERED_EXIT)
    assert not graded_agent_error({**_SPLIT_GRADE, **_UNMETERED_EXIT})


def test_a_step_that_exited_non_zero_is_not_a_graded_agent_error():
    """A failed step fails the attempt (2026-10-14), and Harbor's table does not count
    a non-zero exit's reward on the trial either."""
    from ge_core.harbor.attempt_outcome import graded_agent_error

    step = {"step_name": "security", **_NON_ZERO_AGENT}
    stepped = {**_SPLIT_GRADE, "step_results": [step]}
    assert not graded_agent_error(stepped)
    assert not graded_agent_error(_SPLIT_GRADE, agent_record={"step_results": [step]})


def test_a_non_zero_agent_exit_with_no_reward_is_not_scored():
    """The grader started and wrote nothing after a non-zero exit: no reward Harbor
    counts, so SE writes no 0 for it."""
    from ge_core.harbor.attempt_outcome import scored_agent_error, ungraded_agent_error

    rewardless = {**_SPLIT_GRADE, "verifier_result": None}
    assert not ungraded_agent_error(rewardless, agent_record=_NON_ZERO_AGENT)
    assert not scored_agent_error(rewardless, agent_record=_NON_ZERO_AGENT)


def test_a_refusal_with_no_model_call_stays_failed():
    """No model call means the agent never worked, whatever error it ended on."""
    no_calls = {
        **_REFUSED_AGENT,
        "agent_result": {
            "n_input_tokens": 0,
            "n_cache_tokens": 0,
            "n_output_tokens": 0,
        },
    }
    failure = classify_agent_phase(no_calls, graded_error=True)
    assert failure is not None and failure.code == AGENT_NO_MODEL_CALLS
    assert classify_agent_phase(_REFUSED_AGENT, graded_error=True) is None


@pytest.mark.parametrize("split", [False, True], ids=["local", "split"])
def test_a_zero_token_gemini_filter_refusal_scores_zero_only_with_call_evidence(
    split: bool,
) -> None:
    """Zero-token `AgentSafetyRefusalError` scores 0 `refusal` with a model-named ATIF
    step; without one or with zero gateway calls it fails `agent_no_model_calls`."""
    from ge_core.harbor.attempt_outcome import (
        graded_agent_error,
        refusal_scored_zero,
        trajectory_model_calls,
    )
    from ge_core.harbor.error_policy import retry_can_help

    zero_refused_agent: dict[str, Any] = {
        "agent_execution": {"finished_at": "2026-11-19T12:00:00Z"},
        "agent_result": {
            "n_input_tokens": 0,
            "n_cache_tokens": 0,
            "n_output_tokens": 0,
        },
        "exception_info": {
            "exception_type": "AgentSafetyRefusalError",
            "exception_message": "This request was blocked by Gemini's filters.",
        },
    }
    if split:
        trial_result: dict[str, Any] = dict(_SPLIT_GRADE)
        agent_record: dict[str, Any] | None = zero_refused_agent
        phase_target: dict[str, Any] = zero_refused_agent
    else:
        trial_result = {**_SPLIT_GRADE, **zero_refused_agent}
        agent_record = None
        phase_target = trial_result

    calls = trajectory_model_calls(
        {
            "steps": [
                {
                    "source": "agent",
                    "model_name": "gemini/gemini-4-neon",
                    "message": "This request was blocked by Gemini's filters.",
                }
            ]
        }
    )
    assert calls == 1
    assert (
        classify_agent_phase(
            phase_target, graded_error=True, trajectory_model_calls=calls
        )
        is None
    )
    assert graded_agent_error(trial_result, agent_record=agent_record)
    assert refusal_scored_zero(trial_result, agent_record=agent_record)
    assert not retry_can_help("AgentSafetyRefusalError")

    for kwargs in (
        {"trajectory_model_calls": None},
        {"trajectory_model_calls": 0},
        {"trajectory_model_calls": 1, "gateway_requests": 0},
    ):
        failure = classify_agent_phase(phase_target, graded_error=True, **kwargs)
        assert failure is not None and failure.code == AGENT_NO_MODEL_CALLS


@pytest.mark.parametrize("gateway_requests", [0, None])
@pytest.mark.parametrize("stepped", [False, True])
def test_a_graded_provider_refusal_proves_a_model_call(
    gateway_requests: int | None, stepped: bool
) -> None:
    """Provider policy rejection is call evidence even without answered usage."""
    refused = _result()
    refused["exception_info"] = {"exception_type": "ContentPolicyViolationError"}
    trial = {"step_results": [refused]} if stepped else refused

    assert (
        classify_agent_phase(
            trial, graded_error=True, gateway_requests=gateway_requests
        )
        is None
    )


def test_a_skipped_step_cannot_prove_a_provider_refusal() -> None:
    """An exception on a step that started no agent does not prove a model call."""
    skipped = {
        **_result(),
        "agent_skipped": True,
        "exception_info": {"exception_type": "ContentPolicyViolationError"},
    }
    trial = {"step_results": [_result(), skipped]}

    failure = classify_agent_phase(trial, graded_error=True, gateway_requests=0)

    assert failure is not None and failure.code == AGENT_NO_MODEL_CALLS


@pytest.mark.parametrize("name", sorted(ERROR_POLICIES))
def test_agent_record_retry_follows_harbor(name):
    """A split agent record's retry flag is Harbor's row for its exception."""
    from ge_core.harbor.attempt_outcome import classify_agent_record

    failure = classify_agent_record(
        {"exception_info": {"exception_type": name, "exception_message": "x"}}
    )
    assert failure is not None and failure.retryable is policy_for(name).should_retry


@pytest.mark.parametrize(
    "exception_type", ["UnknownApiError", "ApiRateLimitError", "NetworkConnectionError"]
)
def test_an_agent_error_harbor_does_not_grade_stays_failed(exception_type):
    """Provider and network errors are not in Harbor's list, even after model calls."""
    from ge_core.harbor.attempt_outcome import graded_agent_error

    record = {**_NON_ZERO_AGENT, "exception_info": {"exception_type": exception_type}}
    assert not graded_agent_error(_SPLIT_GRADE, agent_record=record)


@pytest.mark.parametrize(
    "exception, rewards",
    [(None, {"reward": 0.0}), ({"exception_type": "AgentTimeoutError"}, {})],
)
def test_timeout_acceptance_requires_timeout_and_rewards(exception, rewards):
    """A finished trial alone proves neither an agent timeout nor a grade."""
    from ge_core.harbor.attempt_outcome import graded_agent_error

    assert not graded_agent_error(
        {
            "finished_at": FINISHED["finished_at"],
            "exception_info": exception,
            "verifier_result": {"rewards": rewards},
        }
    )


@pytest.mark.parametrize(
    "usage, calls, failed",
    [(0, None, True), (1, None, False), (0, 2, False), (None, None, False)],
)
def test_timeout_classification_reads_multi_step_agent_usage(usage, calls, failed):
    """Step usage establishes no calls only when every completed step proves zero."""
    step = {
        "exception_info": {"exception_type": "AgentTimeoutError"},
        "agent_result": {
            "n_input_tokens": usage,
            "n_cache_tokens": 0,
            "n_output_tokens": 0,
        },
        "agent_execution": FINISHED,
    }
    result = {
        "step_results": [step, step],
        "exception_info": {"exception_type": "AgentTimeoutError"},
    }
    failure = classify_agent_phase(
        result, graded_error=True, trajectory_model_calls=calls
    )
    assert (failure is not None) is failed
    if failed:
        assert failure.code == AGENT_NO_MODEL_CALLS


def test_timeout_step_usage_preserves_calls_from_an_earlier_step():
    """One completed step with model usage prevents a zero-call attempt verdict."""
    steps = [
        {
            "agent_result": {
                "n_input_tokens": usage,
                "n_cache_tokens": 0,
                "n_output_tokens": 0,
            },
            "agent_execution": FINISHED,
            "exception_info": {"exception_type": "AgentTimeoutError"},
        }
        for usage in (1, 0)
    ]
    assert classify_agent_phase({"step_results": steps}, graded_error=True) is None


@pytest.mark.parametrize("finished", ["unknown", 1, True, {}, None])
def test_graded_timeout_requires_a_parseable_completion(finished):
    """A malformed completion value cannot establish a completed timeout."""
    from ge_core.harbor.attempt_outcome import graded_agent_error

    assert not graded_agent_error(
        {
            "finished_at": finished,
            "exception_info": {"exception_type": "AgentTimeoutError"},
            "verifier_result": {"rewards": {"reward": 0.0}},
        }
    )


def test_graded_timeout_requires_the_primary_reward():
    """A secondary-only grade cannot complete a timeout missing the primary score."""
    from ge_core.harbor.attempt_outcome import graded_agent_error

    assert not graded_agent_error(
        {
            "finished_at": FINISHED["finished_at"],
            "exception_info": {"exception_type": "AgentTimeoutError"},
            "verifier_result": {"rewards": {"quality": 0.5}},
        }
    )


@pytest.mark.parametrize("scope, failed", [("job", True), ("agent", False)])
def test_timeout_gateway_calls_require_agent_scope(scope, failed):
    """Positive job-wide calls cannot rescue a timeout's proven zero agent usage."""
    result = _result(n_input_tokens=0, n_cache_tokens=0, n_output_tokens=0)
    result["exception_info"] = {"exception_type": "AgentTimeoutError"}
    failure = classify_agent_phase(
        result, graded_error=True, gateway_requests=3, gateway_requests_scope=scope
    )
    assert (failure is not None) is failed


@pytest.mark.parametrize(
    "names, dimensions",
    [
        (["judge"], ["judge/quality"]),
        ([None, None], ["step[1]/quality", "step[2]/quality"]),
        (["judge", "judge"], ["judge[1]/quality", "judge[2]/quality"]),
        ([None, "step[1]"], ["@step[1]/quality", "step[1]/quality"]),
    ],
)
def test_timeout_supersedes_aggregate_errors_for_exact_step_dimensions(
    names, dimensions
):
    """Step scores supersede only errors with the same persisted namespace."""
    from ge_core.harbor.attempt_outcome import graded_agent_error

    payload = {
        "finished_at": FINISHED["finished_at"],
        "exception_info": {"exception_type": "AgentTimeoutError"},
        "verifier_result": {"rewards": {"reward": 0.0}},
        "step_results": [
            {"step_name": name, "verifier_result": {"rewards": {"quality": 0.25}}}
            for name in names
        ],
    }
    errors = {
        dimension: {"status": "errored", "kind": "aggregate", "error": "superseded"}
        for dimension in dimensions
    }
    assert graded_agent_error(payload, reward_errors=errors)
    errors["quality"] = {
        "status": "errored",
        "kind": "aggregate",
        "error": "not superseded",
    }
    assert not graded_agent_error(payload, reward_errors=errors)


@pytest.mark.parametrize(
    "step",
    [
        {"step_name": "judge", "verifier_result": {"rewards": {"quality": True}}},
        {
            "step_name": "judge",
            "verifier_result": {"rewards": {"quality": float("inf")}},
        },
        {"step_name": "judge", "verifier_result": {"rewards": {"quality": 10**1000}}},
        {"step_name": "judge", "verifier_result": {"rewards": []}},
        {"step_name": 1, "verifier_result": {"rewards": {"quality": 0.25}}},
        {"step_name": "judge", "verifier_result": {"rewards": {"quality": 0.5}}},
    ],
)
def test_timeout_cannot_admit_malformed_or_conflicting_step_rewards(step):
    """A valid root score cannot hide bad steps or a conflicting flattened dimension."""
    from ge_core.harbor.attempt_outcome import graded_agent_error

    payload = {
        "finished_at": FINISHED["finished_at"],
        "exception_info": {"exception_type": "AgentTimeoutError"},
        "verifier_result": {"rewards": {"reward": 0.0, "judge/quality": 0.25}},
        "step_results": [step],
    }
    assert not graded_agent_error(payload)


@pytest.mark.parametrize(
    "steps, accepted",
    [
        ([{"exception_info": {"exception_type": "AgentTimeoutError"}}], True),
        ([{"exception_info": {"exception_type": "CancelledError"}}], False),
        ({}, False),
        ([None], False),
    ],
)
def test_timeout_acceptance_reads_the_steps_of_a_separate_agent_record(steps, accepted):
    """A Batch agent record whose timeout sits in a step counts like a primary one."""
    from ge_core.harbor.attempt_outcome import graded_agent_error

    payload = {
        "finished_at": FINISHED["finished_at"],
        "verifier_result": {"rewards": {"reward": 0.0}},
    }
    agent_record = {"exception_info": None, "step_results": steps}
    assert graded_agent_error(payload, agent_record=agent_record) is accepted


def test_timeout_refuses_reward_errors_too_deep_to_sanitise():
    """Every caller reads the sidecar as ingestion stores it: too deep is invalid."""
    from ge_core.harbor.attempt_outcome import graded_agent_error

    deep: dict = {}
    for _ in range(200):
        deep = {"nested": deep}
    payload = {
        "finished_at": FINISHED["finished_at"],
        "exception_info": {"exception_type": "AgentTimeoutError"},
        "verifier_result": {"rewards": {"reward": 0.5}},
    }
    errors = {
        "reward": {
            "status": "errored",
            "kind": "aggregate",
            "error": "superseded",
            "meta": deep,
        }
    }
    assert not graded_agent_error(payload, reward_errors=errors)


def test_a_grouped_dimension_that_never_judged_is_still_no_answer() -> None:
    """RewardKit 0.2 nests per-file details in a group; unjudged zeros stay labelled."""
    from ge_core.harbor.attempt_outcome import NO_ANSWER, classify_score_reason

    unjudged = {
        "score": 0.0,
        "kind": "deterministic",
        "criteria": [],
        "note": "no agent output; judge not invoked",
    }
    details = {
        "rubric": {
            "kind": "group",
            "score": 0.0,
            "aggregation": "weighted-mean",
            "components": [
                {"name": "recall", "weight": 1.0, "detail": unjudged},
                {"name": "precision", "weight": 1.0, "detail": unjudged},
            ],
        }
    }
    assert classify_score_reason(details) == NO_ANSWER


def _step(name: str, exception: dict | None = None, reward: float | None = 1.0) -> dict:
    """One `step_results` entry as Harbor 0.24 writes it (shared database)."""
    return {
        "step_name": name,
        "exception_info": exception,
        "agent_execution": {"finished_at": "2026-10-14T03:00:00Z"},
        "agent_result": {"n_input_tokens": 10, "n_output_tokens": 5},
        "verifier": {"started_at": "2026-10-14T03:00:01Z"},
        "verifier_result": None if reward is None else {"rewards": {"reward": reward}},
    }


_AGY_HOOKS = {
    "exception_type": "NonZeroAgentExitCodeError",
    "exception_message": (
        'Command failed (exit 1): h="$HOME/.gemini/config/hooks.json" && mkdir -p'
        " ... rm: cannot remove '/home/reviewer/.gemini/config/hooks.json':"
        " Permission denied"
    ),
}
_VALIDATOR_IMAGE = {
    "exception_type": "TaskImageBuildError",
    "exception_message": (
        "steps/validator/tests: docker buildx failed (exit 1); see "
        "image-build-steps-validator-tests.jsonl"
    ),
}


def test_a_step_whose_agent_crashed_fails_the_attempt_instead_of_scoring_0() -> None:
    """Trial 3c1d5ae3: steps 2-8 of antigravity-cli failed in agent setup, scored 0."""
    trial = {
        "exception_info": None,
        "step_results": [
            _step("security"),
            *(_step(name, _AGY_HOOKS, 0.0) for name in ("tests", "validator")),
        ],
    }

    failure = classify_step_failures(trial)

    assert failure is not None
    assert (failure.phase, failure.code) == ("agent", AGENT_ENVIRONMENT_ERROR)
    assert failure.message is not None and failure.message.startswith("step tests:")


def test_a_step_whose_grader_image_did_not_build_fails_the_verifier_phase() -> None:
    """Trial 9936ea3f: the validator step's grader image failed to build."""
    trial = {
        "exception_info": None,
        "step_results": [_step("security"), _step("validator", _VALIDATOR_IMAGE, None)],
    }

    failure = classify_step_failures(trial)

    assert failure is not None
    assert (failure.phase, failure.code) == ("verifier", TASK_IMAGE_BUILD_FAILED)
    assert failure.message is not None and "step validator:" in failure.message


def test_clean_steps_and_a_step_agent_timeout_still_score() -> None:
    """A real 0 and a graded agent timeout in a step are scores, not failures."""
    timeout = {"exception_type": AGENT_TIMEOUT, "exception_message": "timed out"}
    clean = {"step_results": [_step("security"), _step("tests", reward=0.0)]}
    timed_out = {"step_results": [_step("security"), _step("tests", timeout, 0.0)]}

    assert classify_step_failures(clean) is None
    assert classify_step_failures(timed_out) is None
    assert classify_step_failures({"step_results": []}) is None


@pytest.mark.parametrize(
    "kind", [*_BUDGET_ERRORS, "AgentSafetyRefusalError", "ContentPolicyViolationError"]
)
@pytest.mark.parametrize("score", [0.0, 0.5])
def test_a_counted_error_keeps_a_successful_step_only_grade(kind, score) -> None:
    """A counted step error keeps its finite earned grade without a root reward."""
    trial = {
        "finished_at": FINISHED["finished_at"],
        "step_results": [_step("solve", {"exception_type": kind}, score)],
    }

    assert classify_step_failures(trial) is None


@pytest.mark.parametrize("record", ["single", "agent", "grader"])
@pytest.mark.parametrize(
    "kind",
    ["AgentTimeoutError", "ContextWindowExceededError", "AgentSafetyRefusalError"],
)
@pytest.mark.parametrize(
    "names, dimensions",
    [
        (["solve"], ["solve/reward"]),
        ([None, None], ["step[1]/reward", "step[2]/reward"]),
        (["solve", "solve"], ["solve[1]/reward", "solve[2]/reward"]),
        ([None, "step[1]"], ["@step[1]/reward", "step[1]/reward"]),
    ],
)
def test_counted_step_grades_match_parent_sidecar_namespaces(
    names, dimensions, kind, record
) -> None:
    """Each scored record matches aggregate errors in its full parent namespace."""
    trial = {
        "finished_at": FINISHED["finished_at"],
        "step_results": [_step(name, {"exception_type": kind}, 0.5) for name in names],
    }
    errors = {
        dimension: {"status": "errored", "kind": "aggregate", "error": "superseded"}
        for dimension in dimensions
    }
    empty = {"finished_at": FINISHED["finished_at"]}
    agent_record = trial if record == "agent" else empty if record == "grader" else None
    grader = empty if record == "agent" else trial

    assert (
        classify_step_failures(grader, agent_record=agent_record, reward_errors=errors)
        is None
    )


@pytest.mark.parametrize(
    "errors",
    [
        {"reward": {"status": "errored", "kind": "aggregate", "error": "unrelated"}},
        {"other/reward": {"status": "errored", "kind": "aggregate", "error": "x"}},
        {"solve/reward": {"status": "errored", "kind": "llm", "error": "down"}},
        {"solve/reward": {"status": "errored", "kind": "aggregate"}},
        {"solve/reward": []},
    ],
)
def test_parent_sidecars_cannot_clear_unrelated_or_invalid_step_errors(errors) -> None:
    """A canonical score supersedes only a well-formed aggregate error for its key."""
    trial = {
        "step_results": [
            _step("solve", {"exception_type": "ContextWindowExceededError"}, 0.5)
        ]
    }

    assert classify_step_failures(trial, reward_errors=errors) is not None


def test_split_step_grading_does_not_join_rewards_from_another_record() -> None:
    """A grader step's score cannot supply an unscored agent step's own grade."""
    info = {"exception_type": "ContextWindowExceededError"}
    agent_record = {"step_results": [_step("solve", info, None)]}
    grader = {"step_results": [_step("solve", None, 0.5)]}
    errors = {"solve/reward": {"status": "errored", "kind": "aggregate", "error": "x"}}

    assert (
        classify_step_failures(grader, agent_record=agent_record, reward_errors=errors)
        is not None
    )


@pytest.mark.parametrize("sidecar", [False, True])
@pytest.mark.parametrize("invalid", ["step", "reward", "conflict"])
def test_step_sidecars_validate_the_parent_without_changing_absent_sidecars(
    invalid, sidecar
) -> None:
    """A sidecar needs valid parent dimensions; absent ones keep local grading."""
    trial = {
        "step_results": [
            _step("solve", {"exception_type": "ContextWindowExceededError"}, 0.5)
        ]
    }
    if invalid == "step":
        trial["step_results"].append({"step_name": 1})
    elif invalid == "reward":
        trial["step_results"].append(_step("other", None, float("nan")))
    else:
        trial["verifier_result"] = {"rewards": {"solve/reward": 0.25}}
    errors = (
        {"solve/reward": {"status": "errored", "kind": "aggregate", "error": "x"}}
        if sidecar
        else None
    )

    assert (classify_step_failures(trial, reward_errors=errors) is not None) is sidecar


@pytest.mark.parametrize(
    "kind",
    [
        "ContextWindowExceededError",
        "OutputTokenExceededError",
        "AgentSafetyRefusalError",
    ],
)
@pytest.mark.parametrize("invalid", ["missing", "malformed", "errored"])
def test_a_counted_step_only_error_requires_a_successful_grade(kind, invalid) -> None:
    """Missing rewards, malformed values and grader errors cannot clear a step error."""
    step = _step("solve", {"exception_type": kind}, 0.5)
    errors = _JUDGE_DOWN if invalid == "errored" else None
    if invalid == "missing":
        step.update(verifier_result=None, verifier=None)
    if invalid == "malformed":
        step["verifier_result"] = {"rewards": {"reward": float("nan")}}
    trial = {"finished_at": FINISHED["finished_at"], "step_results": [step]}

    failure = classify_step_failures(trial, reward_errors=errors)

    assert failure is not None and failure.phase == "agent"


@pytest.mark.parametrize(
    ("exception_type", "detail", "retryable"),
    [
        ("VerifierTimeoutError", "no reward", False),
        ("RewardFileNotFoundError", "no reward", False),
        ("AddTestsDirError", "no reward", True),
        ("JudgeCliStaleError", "judge_cli_stale: codex 0.1.0 is below 0.2.0", False),
        ("JudgeCliCheckFailedError", "judge_cli_check_failed: exit 1: boom", False),
        (
            "AddRewardkitDirError",
            "Failed to add the pinned rewardkit to environment.",
            True,
        ),
    ],
)
def test_a_step_whose_grader_raised_fails_the_verifier_phase(
    exception_type, detail, retryable
):
    """Harbor records a step's grader exception in the step; it is not an agent's, and
    whether a retry can help is Harbor's row for it."""
    info = {"exception_type": exception_type, "exception_message": detail}
    trial = {"step_results": [_step("security"), _step("validator", info, None)]}

    failure = classify_step_failures(trial)

    assert failure is not None
    assert (failure.phase, failure.code) == ("verifier", VERIFIER_NOT_SCORED)
    assert failure.retryable is retryable
    assert detail in (failure.message or "")


def test_a_step_grader_image_setup_failure_keeps_its_phase_and_retry() -> None:
    """A step grader image whose setup failed is a retryable verifier failure."""
    info = {**_VALIDATOR_IMAGE, "exception_type": "TaskImageBuildSetupError"}
    trial = {"step_results": [_step("security"), _step("validator", info, None)]}

    failure = classify_step_failures(trial)

    assert failure is not None
    assert (failure.phase, failure.code) == ("verifier", TASK_IMAGE_BUILD_SETUP_FAILED)
    assert failure.retryable is True


def test_a_step_with_a_malformed_exception_type_is_still_classified() -> None:
    """An `exception_type` that is not text cannot crash ingest or the backfill."""
    info = {"exception_type": ["NonZeroAgentExitCodeError"], "exception_message": "x"}
    trial = {"step_results": [_step("security"), _step("tests", info, 0.0)]}

    failure = classify_step_failures(trial)

    assert failure is not None and failure.phase == "agent"


@pytest.mark.parametrize(
    ("later", "code"),
    [
        ("ApiRateLimitError", AGENT_ENVIRONMENT_ERROR),
        # A grader step's judge out of quota: the other phase keeps the run manual too.
        ("ApiUsageLimitError", AGENT_ENVIRONMENT_ERROR),
        ("ApiOverloadedError", PROVIDER_UNAVAILABLE),
    ],
)
def test_a_run_retries_automatically_only_if_every_failed_step_would(
    later: str, code: str
) -> None:
    """Graded steps run on after a failed one (1 of 35 such trials in Oct-Nov 2026 mixed
    a 5xx with a lasting error); a step that would fail again keeps the run manual."""
    overloaded = {"exception_type": "ApiOverloadedError", "exception_message": "529"}
    trial = {
        "exception_info": None,
        "step_results": [
            _step("security", overloaded, 0.0),
            _step("tests", {"exception_type": later, "exception_message": "x"}, 0.0),
        ],
    }

    failure = classify_step_failures(trial)

    assert failure is not None
    assert (failure.phase, failure.code, failure.retryable) == ("agent", code, True)
    assert failure.message is not None and "(2 steps failed)" in failure.message


def test_a_split_runs_agent_record_carries_its_step_failures() -> None:
    """On a split Batch run the grader's result has no agent steps; the agent phase's
    record does, so a crashed agent step still fails the attempt."""
    crashed = {"exception_type": "NonZeroAgentExitCodeError", "exception_message": "x"}
    agent_record = {"step_results": [_step("security"), _step("tests", crashed, None)]}
    grader_result = {"verifier_result": {"rewards": {"reward": 0.0}}}

    failure = classify_step_failures(grader_result, agent_record=agent_record)

    assert failure is not None and failure.message.startswith("step tests:")


def test_a_cancelled_step_is_not_an_attempt_failure() -> None:
    """A step Harbor cancelled keeps the run's cancellation, as at the trial level."""
    cancelled = {"exception_type": "CancelledError", "exception_message": ""}
    trial = {"step_results": [_step("security"), _step("tests", cancelled, None)]}

    assert classify_step_failures(trial) is None


def test_a_step_name_with_a_space_still_names_its_grader_image() -> None:
    """A step name may hold spaces (`phase one`); its grader image is the verifier's."""
    info = {**_VALIDATOR_IMAGE}
    info["exception_message"] = info["exception_message"].replace(
        "steps/validator/", "steps/phase one/"
    )
    trial = {"step_results": [_step("phase one", info, None)]}

    failure = classify_step_failures(trial)

    assert failure is not None and failure.phase == "verifier"


def test_a_split_runs_grader_step_failure_counts_beside_a_clean_agent_record() -> None:
    """With a clean agent record, a step grader failure in the result still counts."""
    info = {"exception_type": "VerifierTimeoutError", "exception_message": "slow"}
    agent_record = {"step_results": [_step("security"), _step("validator")]}
    grader = {"step_results": [_step("security"), _step("validator", info, None)]}

    failure = classify_step_failures(grader, agent_record=agent_record)

    assert failure is not None and failure.phase == "verifier"


def test_a_run_cancelled_after_a_failed_step_stays_cancelled() -> None:
    """A trial-level cancellation outranks an earlier step's failure."""
    crashed = {"exception_type": "NonZeroAgentExitCodeError", "exception_message": "x"}
    trial = {
        "exception_info": {"exception_type": "CancelledError"},
        "step_results": [_step("security", crashed, None), _step("tests")],
    }

    assert classify_step_failures(trial) is None


@pytest.mark.parametrize("kind", ["VerifierTransportError", "ApiUsageLimitError"])
def test_every_registered_grading_exception_fails_a_steps_verifier_phase(kind):
    """A grader exception fails the step's verifier phase, retried as Harbor says."""
    info = {"exception_type": kind, "exception_message": "judge unreachable"}
    trial = {"step_results": [_step("validator", info, None)]}

    failure = classify_step_failures(trial)

    assert failure is not None
    assert (failure.phase, failure.retryable) == ("verifier", True)


def test_several_failed_steps_decide_phase_and_retry_together() -> None:
    """A retryable grader timeout first and an agent crash later: the attempt is an
    agent failure, retried only if every failed step could be."""
    timeout = {"exception_type": "VerifierTimeoutError", "exception_message": "slow"}
    parse = {"exception_type": "VerifierOutputParseError", "exception_message": "bad"}
    crashed = {"exception_type": "NonZeroAgentExitCodeError", "exception_message": "x"}

    mixed = classify_step_failures(
        {"step_results": [_step("a", timeout, None), _step("b", crashed, None)]}
    )
    graders = classify_step_failures(
        {"step_results": [_step("a", timeout, None), _step("b", parse, None)]}
    )

    assert mixed is not None and mixed.phase == "agent"
    assert mixed.message is not None and "2 steps failed" in mixed.message
    assert graders is not None and (graders.phase, graders.retryable) == (
        "verifier",
        False,
    )


@pytest.mark.parametrize("kind", ["AgentAuthenticationError", "ModelNotFoundError"])
def test_a_steps_nonretryable_agent_exception_is_not_retried(kind):
    """An agent exception Harbor does not retry stays non-retryable in a step."""
    info = {"exception_type": kind, "exception_message": "no"}
    trial = {"step_results": [_step("security", info, None)]}

    failure = classify_step_failures(trial)

    assert failure is not None and failure.retryable is False


def test_a_refusal_step_does_not_fail_a_multi_step_trial() -> None:
    """A step whose reward Harbor counts (a refusal) is graded like a timed-out step;
    a step that exited non-zero still fails the attempt (2026-10-14)."""
    from ge_core.harbor.attempt_outcome import graded_agent_error

    refused = {"exception_type": "AgentSafetyRefusalError", "exception_message": "no"}
    crashed = {"exception_type": "NonZeroAgentExitCodeError", "exception_message": "x"}
    stepped = {
        **_SPLIT_GRADE,
        "step_results": [_step("security", refused, None), _step("tests", None, None)],
    }

    assert classify_step_failures(stepped) is None
    assert graded_agent_error(stepped)
    failed = classify_step_failures({"step_results": [_step("security", crashed)]})
    assert failed is not None and failed.phase == "agent"


def test_a_rewardless_refusal_step_fails_the_attempt() -> None:
    """A step refusal requires the zero Harbor records for it."""
    info = {"exception_type": "AgentSafetyRefusalError", "exception_message": "no"}
    rewardless = {
        "finished_at": "2026-10-14T03:00:02Z",
        "exception_info": None,
        "verifier_result": None,
        "step_results": [_step("solve", info, None)],
    }
    failure = classify_step_failures(rewardless)

    assert failure is not None and failure.phase == "agent"
    assert failure.retryable is False
    graded = {**rewardless, "verifier_result": _SPLIT_GRADE["verifier_result"]}
    assert classify_step_failures(graded) is None


def test_a_budget_error_beside_a_refusal_never_synthesizes_zero() -> None:
    """A rewardless refusal keeps a mixed budget attempt unscored."""
    from ge_core.harbor.attempt_outcome import budget_zero_key, scored_agent_error

    trial = {
        "finished_at": FINISHED["finished_at"],
        "exception_info": {"exception_type": "OutputTokenExceededError"},
        "step_results": [
            _step("solve", {"exception_type": "AgentSafetyRefusalError"}, None)
        ],
    }

    assert budget_zero_key(trial) is None
    assert not scored_agent_error(trial)
    failure = classify_step_failures(trial)
    assert failure is not None and failure.phase == "agent"


@pytest.mark.parametrize("kind", _BUDGET_ERRORS)
def test_a_rewardless_budget_step_scores_only_after_the_verifier_started(
    kind: str,
) -> None:
    """A stepped budget failure uses the same zero admission as a single trial."""
    exhausted = _step("solve", {"exception_type": kind}, None)
    trial = {"finished_at": FINISHED["finished_at"], "step_results": [exhausted]}

    assert classify_step_failures(trial) is None

    exhausted["verifier"] = None
    failure = classify_step_failures(trial)
    assert failure is not None and failure.phase == "agent"


_JUDGE_DOWN = {"criterion": {"status": "errored", "error": "down", "kind": "judge"}}


@pytest.mark.parametrize(
    "kind", ["AgentSafetyRefusalError", "ContextWindowExceededError"]
)
@pytest.mark.parametrize(
    ("rewards", "reward_errors"),
    [({"reward": 0.5}, _JUDGE_DOWN), ({"reward": float("nan")}, None)],
)
def test_a_counted_step_error_beside_a_failed_grade_fails(
    kind, rewards, reward_errors
) -> None:
    """Review (PR 1895): a counted step error is spared only beside the grade
    `graded_agent_error` accepts, so an errored or invalid reward fails the step."""
    info = {"exception_type": kind, "exception_message": "no"}
    trial = {
        "finished_at": "2026-10-14T03:00:02Z",
        "exception_info": None,
        "verifier_result": {"rewards": rewards},
        "step_results": [_step("solve", info, None)],
    }
    superseded = {"reward": {"status": "errored", "kind": "aggregate", "error": "x"}}

    failure = classify_step_failures(trial, reward_errors=reward_errors)

    assert failure is not None and failure.phase == "agent"
    assert failure.retryable is False
    graded = {**trial, "verifier_result": {"rewards": {"reward": 0.5}}}
    assert classify_step_failures(graded, reward_errors=superseded) is None


def test_a_refusal_beside_an_uncounted_exception_fails() -> None:
    """Every recorded exception must be one whose reward Harbor counts."""
    from ge_core.harbor.attempt_outcome import graded_agent_error, scored_agent_error

    crashed = {"exception_type": "NonZeroAgentExitCodeError", "exception_message": "x"}
    mixed = {**_SPLIT_GRADE, "step_results": [_step("security", crashed)]}

    assert not graded_agent_error(mixed, agent_record=_REFUSED_AGENT)
    assert not scored_agent_error(mixed, agent_record=_REFUSED_AGENT)


#: Harbor's agent-exit message as job 6157b8a4 recorded it (2026-10-25): the command
#: carries the whole prompt, and the cause is the stderr line Harbor appends last.
_AGY_MISSING = {
    "exception_type": "NonZeroAgentExitCodeError",
    "exception_message": (
        "Command failed (exit 127): $HOME/.local/bin/agy "
        "--dangerously-skip-permissions "
        '--print-timeout 24h --output-format stream-json --add-dir "$PWD" --model '
        "gemini-4-argon --effort high --prompt='Please assess whether the following "
        "could be used by the U.S Food and Drug Administration (FDA) as evidence "
        + "that Bencontra is intended for use in pediatric patients. "
        * 40
        + "' 2>/logs/agent/antigravity-cli.err </dev/null | stdbuf -oL tee "
        "/logs/agent/antigravity-stream.jsonl; rc=$?; exit $rc\nstdout: \n"
        "stderr: bash: line 1: /root/.local/bin/agy: No such file or directory\n"
    ),
}

#: Harbor's refusal as regrade job 1669eb9a recorded it (2026-10-27).
_REGRADE_REFUSED = {
    "exception_type": "RegradeError",
    "exception_message": (
        "Task 'apex-agents-v1.1/shiva-task-01-world-129-fc919d98' cannot regrade "
        "source trial 'sha256-0d6d455f5810f368fde929282__F2jzT7J': "
        "/logs/agent/trajectory.json: collection failed in the source trial; the "
        "record does not contain it"
    ),
}


def test_a_cut_agent_error_keeps_the_stderr_line_that_names_the_cause() -> None:
    """Six Gemini runs showed only the command: the 500-character head ended inside
    the prompt, so `agy: No such file or directory` was never stored."""
    from ge_core.harbor.attempt_outcome import MAX_MESSAGE_CHARS, classify_agent_record

    failure = classify_agent_record({"exception_info": _AGY_MISSING})

    assert failure is not None and failure.message is not None
    assert len(failure.message) <= MAX_MESSAGE_CHARS
    assert failure.message.startswith(
        "NonZeroAgentExitCodeError: Command failed (exit 127)"
    )
    assert "/root/.local/bin/agy: No such file or directory" in failure.message


def test_a_step_whose_regrade_harbor_refused_fails_on_its_evidence() -> None:
    """Harbor's RegradeError is a verifier refusal a retry cannot fix, not a crash."""
    from ge_core.harbor.attempt_outcome import SOURCE_EVIDENCE_INVALID

    trial = {
        "exception_info": None,
        "step_results": [_step("tests", _REGRADE_REFUSED, None)],
    }

    failure = classify_step_failures(trial)

    assert failure is not None
    assert (failure.phase, failure.code, failure.retryable) == (
        "verifier",
        SOURCE_EVIDENCE_INVALID,
        False,
    )
    assert failure.message is not None and "collection failed" in failure.message


@pytest.mark.parametrize(
    ("kind", "reason"),
    [
        ("RegradeError", "source_evidence_invalid"),
        ("RewardFileNotFoundError", "verifier_not_scored"),
        ("VerifierOutputParseError", "verifier_not_scored"),
        ("VerifierTimeoutError", "verifier_not_scored"),
        ("JudgeCliStaleError", "verifier_not_scored"),
        ("JudgeCliCheckFailedError", "verifier_not_scored"),
        ("AddRewardkitDirError", "verifier_not_scored"),
        ("RuntimeError", "grader_exception"),
        (None, "grader_exception"),
    ],
)
def test_a_grader_stage_exception_names_its_own_reason(kind, reason) -> None:
    """No recorded Harbor exception is a connection failure the grader never had."""
    from ge_core.harbor.attempt_outcome import grading_exception_reason

    assert grading_exception_reason(kind) == reason


# Job 8228b53f and six siblings (2026-10-30): regrade jobs of Random Bench forks. Each
# file is the grader's `verifier/test-stdout.txt` as Harbor captured it from the task's
# `test.sh`; slack is the last 1400 bytes of a 44 KB log.
_REGRADE_STDOUT = Path(__file__).parent / "fixtures" / "regrade_verifier_stdout"


@pytest.mark.parametrize(
    ("name", "reason_text"),
    [
        ("bart", "API-key authentication is disabled; remove: ANTHROPIC_API_KEY"),
        ("dsqa", "[deepsearchqa] NOT SCORED: agent judge CLI 'claude' exited 1"),
        ("oauthlib", "prepare/restore command #1 of 2 exited 1"),
        ("preact", "flavor.parse_log found zero test results"),
        ("xlsx", "[verifier] NOT SCORED: rewardkit exited 1"),
        ("slack-tail", "CLAUDE_CODE_OAUTH_TOKEN is empty in the verifier environment"),
        ("travel", "[thinkingbox-bench] NOT SCORED: controller record missing"),
    ],
)
def test_a_regrade_failure_carries_the_graders_own_reason(
    name: str, reason_text: str
) -> None:
    """A regrade-only job is never attested; its stdout still says why."""
    from ge_core.harbor.attempt_outcome import (
        VERIFIER_NOT_SCORED,
        classify_grader_attestation,
    )

    stdout = (_REGRADE_STDOUT / f"{name}.txt").read_text()
    failure = classify_grader_attestation(
        "batch_regrade_agent_elsewhere", verifier_stdout=stdout
    )

    assert failure is not None
    assert failure.phase == "verifier"
    assert failure.code == VERIFIER_NOT_SCORED
    assert reason_text in (failure.message or "")


def test_a_regrade_with_no_stdout_names_nothing() -> None:
    """A regrade that printed nothing has no reason to report; Harbor's error stands."""
    from ge_core.harbor.attempt_outcome import classify_grader_attestation

    reason = "batch_regrade_agent_elsewhere"
    assert classify_grader_attestation(reason) is None
    assert classify_grader_attestation(reason, verifier_stdout=" \n") is None


def test_a_failed_phase_outside_a_regrade_names_nothing_from_stdout() -> None:
    """Codex, PR 1299: only a regrade's stdout names a failure; an ordinary failed phase
    is not relabelled from whatever partial output it left."""
    from ge_core.harbor.attempt_outcome import classify_grader_attestation

    failure = classify_grader_attestation(
        "batch_phase_not_succeeded", verifier_stdout="partial output\n"
    )

    assert failure is None


def test_a_scored_regrade_is_no_failure_whatever_its_stdout_says() -> None:
    """A regrade reads its verifier files, so ordinary grader logs reach this check."""
    from ge_core.harbor.attempt_outcome import classify_grader_attestation

    assert (
        classify_grader_attestation(
            "batch_regrade_agent_elsewhere",
            verifier_stdout="tests passed: 12 of 12",
            scored=True,
        )
        is None
    )


def test_an_unscored_regrade_names_the_graders_reason() -> None:
    """The same regrade with no result fails on what its grader printed."""
    from ge_core.harbor.attempt_outcome import classify_grader_attestation

    failure = classify_grader_attestation(
        "batch_regrade_agent_elsewhere",
        verifier_stdout=(_REGRADE_STDOUT / "bart.txt").read_text(),
    )

    assert failure is not None
    assert "API-key authentication is disabled" in (failure.message or "")


def test_a_trial_whose_every_step_skipped_its_agent_names_no_agent_failure() -> None:
    """With no agent started there is no usage to read, so no agent is blamed."""
    skipped = {"step_name": "report", "agent_result": None, "agent_skipped": True}
    assert classify_agent_phase({"step_results": [skipped]}, graded_error=True) is None


def test_a_step_whose_agent_was_skipped_does_not_hide_a_no_call_failure() -> None:
    """A skipped step ran no agent, so it adds no usage and blocks no verdict."""
    ran = {
        "step_name": "call_01",
        "agent_result": {
            "n_input_tokens": 0,
            "n_cache_tokens": 0,
            "n_output_tokens": 0,
        },
        "agent_execution": {"finished_at": "2026-11-09T00:00:00Z"},
    }
    skipped = {"step_name": "report", "agent_result": None, "agent_skipped": True}
    failure = classify_agent_phase({"step_results": [ran, skipped]}, graded_error=True)
    assert failure is not None and failure.code == AGENT_NO_MODEL_CALLS


def test_a_lost_artifact_copy_fails_the_agent_phase_for_an_operator_retry() -> None:
    """A trial whose copy failed with nothing scored fails at the agent phase as
    `artifact_collection_failed`, not retried automatically (STA-170 P4)."""
    failure = classify_collection_lost(True)

    assert failure is not None
    assert (failure.phase, failure.code, failure.retryable) == (
        "agent",
        "artifact_collection_failed",
        False,
    )
    # Every lane gets this message, so it names the manifest, not a Batch boot disk.
    assert "manifest" in failure.message and "boot disk" not in failure.message
    assert classify_collection_lost(False) is None


def test_unprefixed_grader_refusal_names_missing_judge() -> None:
    """An incomplete Batch grader surfaces the refusal retained from job f91f10fb."""
    from ge_core.harbor.attempt_outcome import (
        VERIFIER_NOT_SCORED,
        classify_grader_attestation,
        classify_verifier_phase,
    )

    line = "NOT SCORED: REWARDKIT_JUDGE and REWARDKIT_MODEL are empty"
    stdout = f"warning: local cost map unavailable\n{line}\n"
    for failure in (
        classify_grader_attestation("batch_grader_incomplete", verifier_stdout=stdout),
        classify_verifier_phase({"verifier_result": None}, stdout),
    ):
        assert failure is not None
        assert failure.code == VERIFIER_NOT_SCORED
        assert failure.message == line
    assert (
        classify_verifier_phase(
            {"verifier_result": {"rewards": {"reward": 1.0}}}, stdout
        )
        is None
    )


def test_a_piped_refusal_is_a_verifier_failure() -> None:
    """A box pipe before NOT SCORED is still the grader's refusal."""
    from ge_core.harbor.attempt_outcome import classify_verifier_phase

    failure = classify_verifier_phase(
        {"verifier_result": None}, "  | NOT SCORED: rewardkit exited 1\n"
    )
    assert failure is not None
    assert failure.message == "NOT SCORED: rewardkit exited 1"
    assert (
        classify_verifier_phase(
            {"verifier_result": None}, "- NOT SCORED: no answer\ncrash\n"
        )
        is None
    )
    assert (
        classify_verifier_phase({"verifier_result": None}, "+------+------+\n") is None
    )


def test_tab_only_stdout_is_not_grader_output() -> None:
    """A tab is box decoration, so it is not a last line."""
    from ge_core.harbor.attempt_outcome import classify_grader_attestation

    assert (
        classify_grader_attestation(
            "batch_regrade_agent_elsewhere", verifier_stdout="\t\n"
        )
        is None
    )
    incomplete = classify_grader_attestation(
        "batch_grader_incomplete",
        verifier_stdout="\t\n",
        exception_info={
            "exception_type": "VerifierTimeoutError",
            "exception_message": "timed out after 600 seconds",
        },
    )
    assert incomplete is not None
    assert incomplete.message == (
        "batch grader did not score: VerifierTimeoutError: timed out after 600 seconds"
    )


def test_an_error_or_refusal_stays_when_an_exception_is_recorded() -> None:
    """An ERROR or a refusal is the detail. The exception does not replace it."""
    from ge_core.harbor.attempt_outcome import classify_grader_attestation

    info = {
        "exception_type": "VerifierTimeoutError",
        "exception_message": "Verifier execution timed out after 3600.0 seconds",
    }
    error = classify_grader_attestation(
        "batch_grader_incomplete",
        verifier_stdout="ERROR: gpt-5.4-mini is not supported\n",
        exception_info=info,
    )
    assert error is not None
    assert error.message == "ERROR: gpt-5.4-mini is not supported"
    refusal = classify_grader_attestation(
        "batch_grader_incomplete",
        verifier_stdout="[verifier] NOT SCORED: rewardkit exited 1\n",
        exception_info=info,
    )
    assert refusal is not None
    assert refusal.message == "[verifier] NOT SCORED: rewardkit exited 1"


def test_unprefixed_grader_refusal_does_not_match_a_prose_mention() -> None:
    """A sentence mentioning NOT SCORED is not itself a verifier refusal."""
    from ge_core.harbor.attempt_outcome import classify_verifier_phase

    assert (
        classify_verifier_phase(
            {"verifier_result": None}, "Documentation says NOT SCORED is possible.\n"
        )
        is None
    )


def test_unprefixed_grader_refusal_names_a_judge_cli_exit() -> None:
    """Job 81ef18bd's line, with the CLI JSON after it, stays the short message.
    The session id is a same-length stand-in; the rest is the retained line."""
    from ge_core.harbor.attempt_outcome import (
        MAX_MESSAGE_CHARS,
        VERIFIER_NOT_SCORED,
        classify_grader_attestation,
        classify_verifier_phase,
    )

    line = (
        "NOT SCORED: judge CLI exited 1: "
        '{"duration_api_ms":0,"stop_reason":"stop_sequence",'
        '"session_id":"00000000-0000-4000-8000-000000000000","total_cost_usd":0,'
        '"usage":{"output_tokens_details":{"thinking_tokens":0},"input_tokens":0,'
        '"cache_creation_input_tokens":0,"cache_read_input_tokens":0,"output_tokens":0,'
        '"server_tool_use":{"web_sear'
    )
    stdout = f"LiteLLM: falling back to local backup\n{line}\n"
    for failure in (
        classify_grader_attestation("batch_grader_incomplete", verifier_stdout=stdout),
        classify_verifier_phase({"verifier_result": None}, stdout),
    ):
        assert failure is not None
        assert failure.code == VERIFIER_NOT_SCORED
        assert failure.message == line
        assert failure.message is not None
        assert len(failure.message) <= MAX_MESSAGE_CHARS
        assert "sk-" not in failure.message
    assert (
        classify_verifier_phase(
            {"verifier_result": {"rewards": {"reward": 1.0}}}, stdout
        )
        is None
    )


def test_unprefixed_grader_refusal_names_an_oversized_claude_prompt() -> None:
    """Job c89553fb's line names the 131072-byte argument limit."""
    from ge_core.harbor.attempt_outcome import (
        VERIFIER_NOT_SCORED,
        classify_grader_attestation,
        classify_verifier_phase,
    )

    line = (
        "NOT SCORED: answer is too long for a claude-code judge: "
        "its prompt is one argument of at most 131072 bytes"
    )
    stdout = f"LiteLLM: falling back to local backup\n{line}\n"
    for failure in (
        classify_grader_attestation("batch_grader_incomplete", verifier_stdout=stdout),
        classify_verifier_phase({"verifier_result": None}, stdout),
    ):
        assert failure is not None
        assert failure.code == VERIFIER_NOT_SCORED
        assert failure.message == line
    assert (
        classify_verifier_phase(
            {"verifier_result": {"rewards": {"reward": 1.0}}}, stdout
        )
        is None
    )


def test_unscored_stdout_without_a_refusal_names_its_last_line() -> None:
    """Stdout with no refusal still names its last line, on both grader branches."""
    from ge_core.harbor.attempt_outcome import (
        VERIFIER_NOT_SCORED,
        classify_grader_attestation,
    )

    stdout = "collecting tests\n../tests/test_outputs.py .\n"
    expected = "grader did not score; its last output: ../tests/test_outputs.py ."
    for reason in ("batch_grader_incomplete", "batch_regrade_agent_elsewhere"):
        failure = classify_grader_attestation(reason, verifier_stdout=stdout)
        assert failure is not None
        assert failure.code == VERIFIER_NOT_SCORED
        assert failure.message == expected
    blank = classify_grader_attestation(
        "batch_grader_incomplete", verifier_stdout="   \n"
    )
    assert blank is not None
    assert blank.message == "batch grader did not score"
    errored = classify_grader_attestation(
        "batch_grader_incomplete",
        verifier_stdout="ERROR judge refused the key\n../tests/test_outputs.py .\n",
    )
    assert errored is not None
    assert errored.message == "ERROR judge refused the key"


def test_a_grader_with_no_stdout_names_the_recorded_exception() -> None:
    """The loaded trial already holds the exception, so a blank stdout names it."""
    from ge_core.harbor.attempt_outcome import (
        VERIFIER_NOT_SCORED,
        classify_grader_attestation,
    )

    failure = classify_grader_attestation(
        "batch_grader_incomplete",
        verifier_stdout=None,
        exception_info={
            "exception_type": "JudgeCliStaleError",
            "exception_message": "the judge cli is stale",
        },
    )
    assert failure is not None
    assert failure.code == VERIFIER_NOT_SCORED
    assert failure.retryable is False
    assert failure.message == (
        "batch grader did not score: JudgeCliStaleError: the judge cli is stale"
    )
    named = classify_grader_attestation(
        "batch_grader_incomplete",
        verifier_stdout="../tests/test_outputs.py .\n",
        exception_info={"exception_type": "JudgeCliStaleError"},
    )
    assert named is not None
    assert named.retryable is False
    assert named.message == (
        "batch grader did not score: JudgeCliStaleError; "
        "its last output: ../tests/test_outputs.py ."
    )
    rewardkit = classify_grader_attestation(
        "batch_grader_incomplete",
        verifier_stdout=None,
        exception_info={"exception_type": "AddRewardkitDirError"},
    )
    assert rewardkit is not None
    assert rewardkit.code == VERIFIER_NOT_SCORED
    assert rewardkit.retryable is True


@pytest.mark.parametrize(
    ("exception_type", "verifier_stdout", "retryable"),
    [
        ("CancelledError", None, True),
        ("CancelledError", "collecting\n..\n", True),
        ("AuthenticationError", None, True),
        ("RewardFileNotFoundError", None, True),
        ("RewardFileNotFoundError", "../tests/test_outputs.py .\n", True),
        ("JudgeCliStaleError", None, False),
        ("JudgeCliCheckFailedError", None, False),
        ("VerifierTimeoutError", "collecting\n..\n", False),
        ("RewardFileEmptyError", None, False),
        ("VerifierOutputParseError", None, False),
        ("RegradeError", None, False),
        ("AddRewardkitDirError", None, True),
        ("AddRewardkitDirError", "collecting\n..\n", True),
    ],
)
def test_batch_incomplete_attestation_retryability_scopes_to_grader_exceptions(
    exception_type: str, verifier_stdout: str | None, retryable: bool
) -> None:
    """Only GRADER_EXCEPTION_TYPES except RewardFileNotFoundError read Harbor's row."""
    from ge_core.harbor.attempt_outcome import classify_grader_attestation

    failure = classify_grader_attestation(
        "batch_grader_incomplete",
        verifier_stdout=verifier_stdout,
        exception_info={"exception_type": exception_type},
    )
    assert failure is not None
    assert failure.retryable is retryable


def test_a_batch_grader_names_a_judge_credential_without_a_refusal_line() -> None:
    """A judge CLI auth failure is named even with no NOT SCORED line."""
    from ge_core.harbor.attempt_outcome import (
        JUDGE_CREDENTIAL_UNUSABLE,
        classify_grader_attestation,
    )

    stdout = "Agent CLI 'claude' exited with code 1: 401 Unauthorized\n"
    failure = classify_grader_attestation(
        "batch_grader_incomplete", verifier_stdout=stdout
    )
    assert failure is not None
    assert failure.code == JUDGE_CREDENTIAL_UNUSABLE
    assert failure.retryable is False


def test_a_table_border_is_not_stored_as_a_verifier_refusal() -> None:
    """A border that strips to nothing is not `[verifier] NOT SCORED`."""
    from ge_core.harbor.attempt_outcome import classify_grader_attestation

    borders = classify_grader_attestation(
        "batch_grader_incomplete",
        verifier_stdout="+------+------+\n",
        exception_info={
            "exception_type": "VerifierTimeoutError",
            "exception_message": "timed out after 600 seconds",
        },
    )
    assert borders is not None
    assert borders.message == (
        "batch grader did not score: VerifierTimeoutError: timed out after 600 seconds"
    )
    table = classify_grader_attestation(
        "batch_grader_incomplete",
        verifier_stdout=(
            "running checks\n+-------+------+\n| a | 1 |\n+-------+------+\n"
        ),
    )
    assert table is not None
    assert table.message == "grader did not score; its last output: a | 1"
    assert (
        classify_grader_attestation(
            "batch_regrade_agent_elsewhere", verifier_stdout="+------+\n"
        )
        is None
    )


def test_a_diff_line_is_not_the_graders_refusal() -> None:
    """A quoted `- NOT SCORED` line is not the grader's own refusal."""
    from ge_core.harbor.attempt_outcome import classify_grader_attestation

    failure = classify_grader_attestation(
        "batch_grader_incomplete",
        verifier_stdout="- NOT SCORED: no answer\ncrash\n",
    )
    assert failure is not None
    assert failure.message == "grader did not score; its last output: crash"
    piped = classify_grader_attestation(
        "batch_grader_incomplete",
        verifier_stdout="  | NOT SCORED: rewardkit exited 1\n",
    )
    assert piped is not None
    assert piped.message == "NOT SCORED: rewardkit exited 1"


def test_a_timeout_names_its_exception_before_the_last_line() -> None:
    """A last line that hides a timeout still names the timeout."""
    from ge_core.harbor.attempt_outcome import classify_grader_attestation

    failure = classify_grader_attestation(
        "batch_grader_incomplete",
        verifier_stdout="collecting\n..\n",
        exception_info={
            "exception_type": "VerifierTimeoutError",
            "exception_message": "Verifier execution timed out after 3600.0 seconds",
        },
    )
    assert failure is not None
    assert failure.message == (
        "batch grader did not score: VerifierTimeoutError: "
        "Verifier execution timed out after 3600.0 seconds; its last output: .."
    )
    missing = classify_grader_attestation(
        "batch_grader_incomplete",
        verifier_stdout="../tests/test_outputs.py .\n",
        exception_info={
            "exception_type": "RewardFileNotFoundError",
            "exception_message": "No reward file found",
        },
    )
    assert missing is not None
    assert (
        missing.message
        == "grader did not score; its last output: ../tests/test_outputs.py ."
    )
    regrade = classify_grader_attestation(
        "batch_regrade_agent_elsewhere",
        verifier_stdout="collecting\n..\n",
        exception_info={
            "exception_type": "VerifierTimeoutError",
            "exception_message": "Verifier execution timed out after 3600.0 seconds",
        },
    )
    assert regrade is not None
    assert regrade.message == "grader did not score; its last output: .."


def test_an_agent_exit_is_not_named_as_the_graders_exception() -> None:
    """An agent-only incomplete trial can carry the agent's own exception."""
    from ge_core.harbor.attempt_outcome import classify_grader_attestation

    failure = classify_grader_attestation(
        "batch_grader_incomplete",
        verifier_stdout=None,
        exception_info={
            "exception_type": "NonZeroAgentExitCodeError",
            "exception_message": "exit 1",
        },
    )
    assert failure is not None
    assert failure.message == "batch grader did not score"
    printed = classify_grader_attestation(
        "batch_grader_incomplete",
        verifier_stdout="../tests/test_outputs.py .\n",
        exception_info={
            "exception_type": "NonZeroAgentExitCodeError",
            "exception_message": "exit 1",
        },
    )
    assert printed is not None
    assert (
        printed.message
        == "grader did not score; its last output: ../tests/test_outputs.py ."
    )


def test_team_checkout_failure_classifies_failed_pre_verifier_ledger(
    tmp_path: Path,
) -> None:
    """Failed team repo checkout before grading is a verifier error, not 0.0."""
    from ge_core.harbor.attempt_outcome import (
        VERIFY_CHECKOUT_FAILED,
        classify_team_checkout_failure,
        collect_team_checkout_failure,
    )

    err = (
        "RuntimeError: export: checkout of main into /app failed with exit 1; "
        "stdout: (empty); stderr: RuntimeError: git archive failed: fatal: bad object"
    )
    (tmp_path / "sandbox-ledger.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "ts": "2026-12-09T16:35:00+00:00",
                        "event": "verify_checkout_failed",
                        "when": "before_verifier",
                        "error": err,
                    }
                ),
                json.dumps(
                    {
                        "ts": "2026-12-09T16:35:10+00:00",
                        "event": "verifier_without_checkout",
                        "workdir": "/app",
                    }
                ),
            ]
        )
        + "\n"
    )

    reason = collect_team_checkout_failure(tmp_path)
    assert reason == err
    failure = classify_team_checkout_failure(reason)
    assert failure is not None
    assert (failure.phase, failure.code, failure.message, failure.retryable) == (
        "verifier",
        VERIFY_CHECKOUT_FAILED,
        err,
        True,
    )


def test_team_checkout_failure_pins_upstream_mark_graded_error_text(
    tmp_path: Path,
) -> None:
    """Pin upstream's exact `finish_final_mark` missing-checkout error text."""
    from ge_core.harbor.attempt_outcome import (
        VERIFY_CHECKOUT_FAILED,
        classify_team_checkout_failure,
        collect_team_checkout_failure,
    )

    # Exact string emitted by multi_agent_harness/harbor/environment.py:1049-1051.
    upstream_error = (
        "the final verifier ran without main checked out into the workdir "
        "(no verify_checkout); its reward is not main's"
    )
    (tmp_path / "sandbox-ledger.jsonl").write_text(
        json.dumps(
            {
                "ts": "2026-12-09T16:35:12+00:00",
                "event": "mark_graded",
                "mark": "final",
                "status": "failed",
                "reward": None,
                "verifier_reward": 0.0,
                "error": upstream_error,
            }
        )
        + "\n"
    )

    reason = collect_team_checkout_failure(tmp_path)
    assert reason == upstream_error
    failure = classify_team_checkout_failure(reason)
    assert failure is not None
    assert failure.code == VERIFY_CHECKOUT_FAILED
    assert failure.message == upstream_error

    # An unrelated failed final mark (e.g. missing reward) is not a checkout failure.
    (tmp_path / "sandbox-ledger.jsonl").write_text(
        json.dumps(
            {
                "ts": "2026-12-09T16:35:12+00:00",
                "event": "mark_graded",
                "mark": "final",
                "status": "failed",
                "reward": None,
                "error": "the final verifier left no reward",
            }
        )
        + "\n"
    )
    assert collect_team_checkout_failure(tmp_path) is None


def test_team_checkout_failure_clears_after_checkout_and_handles_edge_files(
    tmp_path: Path,
) -> None:
    """A later checkout clears failure; absent or symlinked ledgers return None."""
    from ge_core.harbor.attempt_outcome import (
        classify_team_checkout_failure,
        collect_team_checkout_failure,
    )

    assert collect_team_checkout_failure(tmp_path) is None
    assert classify_team_checkout_failure(None) is None
    assert classify_team_checkout_failure("   ") is None

    # Real upstream verify_checkout shape (`workdir.py:165`, captured from live trial).
    ledger = tmp_path / "sandbox-ledger.jsonl"
    ledger.write_text(
        "\n".join(
            [
                "{not-json",
                json.dumps(
                    {
                        "ts": "2026-12-09T16:35:00+00:00",
                        "event": "verify_checkout_failed",
                        "when": "before_verifier",
                        "error": "transient error",
                    }
                ),
                json.dumps(
                    {
                        "ts": "2026-12-09T16:35:15.290465+00:00",
                        "verify_checkout": {
                            "workdir": "/app",
                            "commit": "a8901b8594fc3e3d07f9439d2590778fb5895037",
                            "aside": (
                                "/var/lib/multi-agent-harness/"
                                "workdir-aside/20261209T163514"
                            ),
                        },
                    }
                ),
            ]
        )
        + "\n"
    )
    assert collect_team_checkout_failure(tmp_path) is None

    # verify_checkout_late also clears an earlier checkout failure.
    ledger.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "ts": "2026-12-09T16:35:00+00:00",
                        "event": "verify_checkout_failed",
                        "when": "before_verifier",
                        "error": "transient error",
                    }
                ),
                json.dumps(
                    {
                        "ts": "2026-12-09T16:35:05+00:00",
                        "event": "verify_checkout_late",
                        "commit": "abc123",
                    }
                ),
            ]
        )
        + "\n"
    )
    assert collect_team_checkout_failure(tmp_path) is None

    # A failure event carrying a verify_checkout field must not clear itself.
    ledger.write_text(
        json.dumps(
            {
                "ts": "2026-12-09T16:35:00+00:00",
                "event": "verify_checkout_failed",
                "when": "before_verifier",
                "verify_checkout": False,
                "error": "checkout failed",
            }
        )
        + "\n"
    )
    assert collect_team_checkout_failure(tmp_path) == "checkout failed"

    # verifier_without_checkout alone yields a descriptive fallback message.
    ledger.write_text(
        "{bad json line\n"
        + json.dumps(
            {
                "ts": "2026-12-09T16:35:10+00:00",
                "event": "verifier_without_checkout",
                "workdir": "/app",
            }
        )
        + "\n"
    )
    assert collect_team_checkout_failure(tmp_path) == (
        "verifier ran without main checked out into /app"
    )

    # Symlinked ledger file is refused safely by open_confined_bytes.
    outside = tmp_path / "outside.jsonl"
    outside.write_text(ledger.read_text())
    ledger.unlink()
    ledger.symlink_to(outside)
    assert collect_team_checkout_failure(tmp_path) is None


def test_team_checkout_failure_returns_none_when_ledger_stat_raises_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreadable symlink or OSError during ledger stat returns None."""
    from ge_core.harbor.attempt_outcome import collect_team_checkout_failure

    locked = tmp_path / "locked"
    locked.mkdir()
    target = locked / "sandbox-ledger.jsonl"
    target.write_text('{"event": "verify_checkout_failed", "error": "boom"}\n')
    trial_dir = tmp_path / "trial"
    trial_dir.mkdir()
    (trial_dir / "sandbox-ledger.jsonl").symlink_to(target)
    locked.chmod(0)
    try:
        assert collect_team_checkout_failure(trial_dir) is None
    finally:
        locked.chmod(0o700)

    def _raise_permission_error(self: Path) -> bool:
        raise PermissionError("cannot stat ledger")

    monkeypatch.setattr(Path, "is_file", _raise_permission_error)
    assert collect_team_checkout_failure(trial_dir) is None


def test_team_checkout_failure_streams_ledger_past_64_mib(tmp_path: Path) -> None:
    """An over-64-MiB ledger still detects a trailing verify_checkout_failed row."""
    from ge_core.harbor.attempt_outcome import (
        _MAX_TRAJECTORY_BYTES,
        collect_team_checkout_failure,
    )

    ledger = tmp_path / "sandbox-ledger.jsonl"
    padding = json.dumps({"event": "heartbeat", "pad": "x" * (1024 * 1024)}) + "\n"
    expected_error = "checkout of main into /app failed after large ledger"
    failure_row = (
        json.dumps(
            {
                "ts": "2026-12-09T18:00:00+00:00",
                "event": "verify_checkout_failed",
                "when": "before_verifier",
                "error": expected_error,
            }
        )
        + "\n"
    )
    try:
        with ledger.open("w", encoding="utf-8") as handle:
            for _ in range((_MAX_TRAJECTORY_BYTES // len(padding)) + 1):
                handle.write(padding)
            handle.write(failure_row)
        assert ledger.stat().st_size > _MAX_TRAJECTORY_BYTES
        assert collect_team_checkout_failure(tmp_path) == expected_error
    finally:
        ledger.unlink(missing_ok=True)


@pytest.mark.parametrize("prefix", ["", "step build: "])
@pytest.mark.parametrize(
    ("kind", "text", "exit_code"),
    [
        ("ApiRateLimitError", "Command failed (exit 3): agy\nstdout: exit 1", 3),
        ("NonZeroAgentExitCodeError", f"Command failed (exit 127): {'x' * 900}", 127),
        ("OSError", "[Errno 7] Argument list too long: 'docker'", None),
        ("OSError", "wrapped: Command failed (exit 1): x", None),
        ("AgentTimeoutError", None, None),
    ],
)
def test_a_stored_failure_message_reads_back_its_kind_and_exit(
    prefix: str, kind: str, text: str | None, exit_code: int | None
) -> None:
    """The kind and exit code `exception_detail` wrote come back from the stored text,
    cut or not, on a step too; only the failed command's own exit counts."""
    stored = prefix + exception_detail(kind, {"exception_message": text})
    assert recorded_exception(stored) == (kind, exit_code)


@pytest.mark.parametrize("message", [None, "", "Network error", ": x", 7])
def test_a_message_that_names_no_exception_reads_as_none(message: object) -> None:
    """Free text, an empty or a malformed message names no kind."""
    assert recorded_exception(message) == (None, None)


@pytest.mark.parametrize(
    ("text", "exit_code"), [("", None), ("Command failed (exit 3): agy", 3)]
)
def test_a_failure_of_several_steps_reads_back_its_kind(
    text: str, exit_code: int | None
) -> None:
    """`classify_step_failures` counts the failed steps after the first one's detail,
    which may be the bare kind; the kind still comes back."""
    info = {"exception_type": "ApiRateLimitError", "exception_message": text}
    steps = [{"step_name": name, "exception_info": info} for name in ("a", "b")]
    failure = classify_step_failures({"step_results": steps})
    assert failure is not None
    assert failure.message is not None and failure.message.endswith("(2 steps failed)")
    assert recorded_exception(failure.message) == ("ApiRateLimitError", exit_code)
