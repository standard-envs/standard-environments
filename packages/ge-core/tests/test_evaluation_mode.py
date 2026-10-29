"""Human preference validates output integrity without pretending to score quality."""

import pytest

from ge_core.evaluation import (
    EvaluationMode,
    disabled_verification,
    review_status,
    task_evaluation_mode,
)
from ge_core.harbor.scoring import NoMainScore, main_score


def test_legacy_tasks_keep_scored_semantics():
    """Existing tasks keep both the default mode and preferred reward selection."""
    assert task_evaluation_mode({}) == EvaluationMode.SCORED
    assert main_score({"reward": 0.25, "continue": 1.0}) == 0.25


def test_supported_mode_is_read_only_from_metadata_ge():
    """Task metadata is the sole authoring source and misspellings fail closed."""
    assert (
        task_evaluation_mode(
            {"metadata": {"ge": {"evaluation_mode": "human_preference"}}}
        )
        == EvaluationMode.HUMAN_PREFERENCE
    )
    with pytest.raises(ValueError, match="evaluation_mode"):
        task_evaluation_mode(
            {"metadata": {"ge": {"evaluation_mode": "human_preferences"}}}
        )


@pytest.mark.parametrize("integrity", [0.0, 1.0])
def test_human_gate_selects_exact_root_integrity(integrity):
    """Continuation and namespaced step dimensions cannot replace root integrity."""
    assert (
        main_score(
            {
                "reward": 0.8,
                "output_integrity": integrity,
                "continue": 1.0,
                "round-1/output_integrity": 1 - integrity,
            },
            EvaluationMode.HUMAN_PREFERENCE,
        )
        == integrity
    )


@pytest.mark.parametrize(
    "rewards",
    [{"continue": 1.0}, {"round-1/output_integrity": 1.0}, {"output_integrity": 0.5}],
)
def test_human_gate_refuses_missing_or_nonbinary_integrity(rewards):
    """No alternative dimension or fractional value can pass the technical gate."""
    with pytest.raises(NoMainScore, match="root output_integrity"):
        main_score(rewards, EvaluationMode.HUMAN_PREFERENCE)


@pytest.mark.parametrize(
    "rewards,finished,failed,errored,expected",
    [
        ({"output_integrity": 1.0}, True, False, False, "ready"),
        ({"output_integrity": 0.0}, True, False, False, "invalid"),
        ({"continue": 0.0}, True, False, False, "unavailable"),
        ({"output_integrity": 1.0}, False, False, False, "pending"),
        ({"output_integrity": 1.0}, True, True, False, "failed"),
        ({"output_integrity": 1.0}, True, False, True, "failed"),
    ],
)
def test_review_readiness_never_hides_a_failure(
    rewards, finished, failed, errored, expected
):
    """Readiness preserves errors and in-flight status independently of integrity."""
    assert (
        review_status(
            EvaluationMode.HUMAN_PREFERENCE,
            rewards,
            finished=finished,
            failed=failed,
            errored=errored,
        )
        == expected
    )
    assert review_status(EvaluationMode.SCORED, rewards, finished=finished) is None


def test_verification_disabled_is_refused_only_for_human_preference():
    """The launch guard protects human output without changing scored jobs."""
    assert disabled_verification(
        EvaluationMode.HUMAN_PREFERENCE, {"verifier": {"disable": True}}
    )
    assert not disabled_verification(
        EvaluationMode.SCORED, {"verifier": {"disable": True}}
    )
    assert not disabled_verification(EvaluationMode.HUMAN_PREFERENCE, {})


@pytest.mark.parametrize(
    "config",
    [
        {"metadata": "human_preference"},
        {"metadata": []},
        {"metadata": None},
        {"metadata": True},
        {"metadata": {"ge": "human_preference"}},
        {"metadata": {"ge": []}},
        {"metadata": {"ge": None}},
        {"metadata": {"ge": 1}},
    ],
)
def test_present_malformed_evaluation_namespaces_are_rejected(config):
    """Present metadata namespaces must be tables before a mode can default."""
    with pytest.raises(ValueError, match="metadata"):
        task_evaluation_mode(config)


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"metadata": {}},
        {"metadata": {"ge": {}}},
        {"metadata": {"title": "Legacy task"}},
        {"metadata": {"ge": {"image_policy": "on_demand"}}},
    ],
)
def test_absent_evaluation_mode_in_valid_tables_defaults_scored(config):
    """Absent mode keeps legacy behavior when each present namespace is a table."""
    assert task_evaluation_mode(config) == EvaluationMode.SCORED


@pytest.mark.parametrize(
    "failed,errored,expected",
    [(False, False, "unavailable"), (True, False, "failed"), (False, True, "failed")],
    ids=[
        "unvalidated-evidence",
        "agent-failure-precedence",
        "verifier-error-precedence",
    ],
)
def test_unvalidated_evidence_prevents_human_readiness(failed, errored, expected):
    """Invalid evidence cannot look ready or replace the ordinary failure state."""
    assert (
        review_status(
            EvaluationMode.HUMAN_PREFERENCE,
            {"output_integrity": 1.0},
            finished=True,
            failed=failed,
            errored=errored,
            evidence_invalid=True,
        )
        == expected
    )
    assert (
        review_status(
            EvaluationMode.SCORED,
            {"reward": 1.0},
            finished=True,
            evidence_invalid=True,
        )
        is None
    )
    assert (
        review_status(
            EvaluationMode.HUMAN_PREFERENCE,
            {"output_integrity": 1.0},
            finished=True,
        )
        == "ready"
    )
