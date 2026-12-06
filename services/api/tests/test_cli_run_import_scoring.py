"""Check CLI import outcomes for provider refusals and exhausted budgets."""

from __future__ import annotations

import pytest

from ge_api.services import cli_run_import
from ge_api.services.cli_run_artifacts import _validate_completed_grade
from ge_api.services.results import _TrialCandidate, _TrialEvidence
from ge_core.harbor.evidence import EvidenceAuthority, EvidenceReason
from ge_core.ports.runner import RunStatus


@pytest.mark.parametrize("agent", ["oracle", "claude-code"])
def test_import_fails_a_non_zero_agent_exit_for_every_agent(agent: str) -> None:
    """Harbor 0.28 records the oracle's non-zero `solve.sh` exit as it does any agent's;
    the imported run fails whatever the verifier scored."""
    finished = "2026-12-05T23:00:00Z"
    payload = {
        "finished_at": finished,
        "agent_info": {"name": agent},
        "exception_info": {"exception_type": "NonZeroAgentExitCodeError"},
        "agent_execution": {"finished_at": finished},
        "verifier_result": {"rewards": {"reward": 1.0}},
    }

    assert cli_run_import._status(payload) == RunStatus.FAILED


@pytest.mark.parametrize("agent", ["oracle", "claude-code"])
def test_import_fails_a_split_runs_non_zero_agent_exit_for_every_agent(
    agent: str,
) -> None:
    """A split run's agent record carrying a non-zero exit fails the imported run, the
    oracle's `solve.sh` exit included, even after the grader scored it."""
    finished = "2026-12-05T23:00:00Z"
    grader = {
        "finished_at": finished,
        "verifier": {"started_at": finished},
        "verifier_result": {"rewards": {"reward": 1.0}},
    }
    evidence = _TrialEvidence(
        agent_record={
            "finished_at": finished,
            "agent_info": {"name": agent},
            "exception_info": {"exception_type": "NonZeroAgentExitCodeError"},
            "agent_execution": {"finished_at": finished},
        },
        authority="batch_attested",
        batch_tree=True,
        reward_details_present=True,
    )

    assert cli_run_import._status(grader, evidence=evidence) == RunStatus.FAILED


@pytest.mark.parametrize(
    ("kind", "status"),
    [
        ("ContentPolicyViolationError", RunStatus.SUCCEEDED),
        ("AgentSafetyRefusalError", RunStatus.FAILED),
    ],
)
def test_import_distinguishes_provider_rejection_from_a_call_free_safety_refusal(
    kind: str, status: RunStatus
) -> None:
    """The provider's rejection proves a model call when usage is zero."""
    finished = "2026-10-07T13:00:00Z"
    payload = {
        "finished_at": finished,
        "exception_info": {"exception_type": kind},
        "agent_execution": {"finished_at": finished},
        "agent_result": {
            "n_input_tokens": 0,
            "n_cache_tokens": 0,
            "n_output_tokens": 0,
        },
        "verifier_result": {"rewards": {"reward": 0.0}},
    }

    assert cli_run_import._status(payload) == status


@pytest.mark.parametrize("stepped", [False, True])
@pytest.mark.parametrize(
    ("authority", "reason", "read_sidecars", "status"),
    [
        ("batch_attested", None, True, RunStatus.SUCCEEDED),
        ("invalid", "batch_source_trial_mismatch", False, RunStatus.FAILED),
    ],
)
def test_import_scores_a_split_budget_error_only_with_readable_grader_evidence(
    authority: EvidenceAuthority,
    reason: EvidenceReason | None,
    read_sidecars: bool,
    status: RunStatus,
    stepped: bool,
) -> None:
    """An import needs readable Batch grading evidence to synthesize a zero."""
    finished = "2026-10-07T13:00:00Z"
    agent = {
        "finished_at": finished,
        "exception_info": {"exception_type": "OutputLengthExceededError"},
        "agent_execution": {"finished_at": finished},
        "agent_result": {
            "n_input_tokens": 5,
            "n_cache_tokens": 0,
            "n_output_tokens": 0,
        },
    }
    grader = {
        "finished_at": finished,
        "verifier": {"started_at": "2026-10-07T12:59:00Z"},
        "verifier_result": None,
    }
    evidence = _TrialEvidence(
        agent_record=(
            {"finished_at": finished, "step_results": [{"step_name": "solve", **agent}]}
            if stepped
            else agent
        ),
        authority=authority,
        reason=reason,
        batch_tree=True,
        reward_details_present=read_sidecars,
    )

    assert cli_run_import._status(grader, evidence=evidence) == status


@pytest.mark.parametrize(
    "exception_type",
    ["ContextWindowExceededError", "OutputLengthExceededError"],
)
def test_completed_grade_accepts_rewardless_budget_error_with_checked_batch_sidecars(
    exception_type: str,
) -> None:
    """Checked Batch grader sidecars admit a synthetic zero for exhausted budget."""
    candidate = _rewardless_budget_candidate(
        exception_type,
        _TrialEvidence(
            authority="batch_attested",
            batch_tree=True,
            reward_details_present=True,
        ),
    )

    _validate_completed_grade(candidate)


@pytest.mark.parametrize(
    "exception_type",
    ["ContextWindowExceededError", "OutputLengthExceededError"],
)
@pytest.mark.parametrize(
    ("authority", "reason", "sidecars_present"),
    [
        pytest.param("legacy_unverified", None, False, id="unreadable-sidecars"),
        pytest.param(
            "invalid", "batch_task_digest_mismatch", True, id="invalid-batch-binding"
        ),
    ],
)
def test_completed_grade_rejects_rewardless_budget_error_without_checked_batch_sidecars(
    exception_type: str,
    authority: EvidenceAuthority,
    reason: EvidenceReason | None,
    sidecars_present: bool,
) -> None:
    """Unreadable or invalid Batch grading evidence cannot admit a synthetic zero."""
    candidate = _rewardless_budget_candidate(
        exception_type,
        _TrialEvidence(
            authority=authority,
            reason=reason,
            batch_tree=True,
            reward_details_present=sidecars_present,
        ),
    )

    with pytest.raises(ValueError, match="trial failed or has no result"):
        _validate_completed_grade(candidate)


@pytest.mark.parametrize(
    ("split", "refusal"),
    [(False, "trial failed or has no result"), (True, "trial is a failed attempt")],
)
@pytest.mark.parametrize("agent", ["oracle", "claude-code"])
def test_completed_grade_refuses_a_non_zero_agent_exit_for_every_agent(
    agent: str, split: bool, refusal: str
) -> None:
    """Protected import refuses a scored trial whose agent exited non-zero, whole or
    split, the oracle's `solve.sh` exit included."""
    finished = "2026-12-05T23:00:00Z"
    agent_part = {
        "agent_info": {"name": agent, "version": "1.0.0", "model_info": None},
        "exception_info": {
            "exception_type": "NonZeroAgentExitCodeError",
            "exception_message": "Oracle solution exited with code 3",
        },
        "agent_execution": {"finished_at": finished},
        "agent_result": {"n_input_tokens": None, "n_output_tokens": None},
    }
    grader = {
        "finished_at": finished,
        "verifier": {"started_at": finished},
        "verifier_result": {"rewards": {"reward": 1.0}},
    }
    candidate = _TrialCandidate(
        result=grader if split else {**grader, **agent_part},
        evidence=(
            _TrialEvidence(
                authority="batch_attested",
                batch_tree=True,
                reward_details_present=True,
                agent_record={"finished_at": finished, **agent_part},
            )
            if split
            else _TrialEvidence()
        ),
    )

    with pytest.raises(ValueError, match=refusal):
        _validate_completed_grade(candidate)


def _rewardless_budget_candidate(
    exception_type: str, evidence: _TrialEvidence
) -> _TrialCandidate:
    """Build the completed, rewardless trial shape a Batch reader would admit."""
    finished = "2026-10-07T13:00:00Z"
    return _TrialCandidate(
        result={
            "finished_at": finished,
            "exception_info": {"exception_type": exception_type},
            "agent_execution": {"finished_at": finished},
            "agent_result": {
                "n_input_tokens": 5,
                "n_cache_tokens": 0,
                "n_output_tokens": 0,
            },
            "verifier": {"started_at": "2026-10-07T12:59:00Z"},
            "verifier_result": None,
        },
        evidence=evidence,
    )
