"""SE reads Harbor's error policy table at the pin and keeps no list of its own."""

from __future__ import annotations

import inspect

import pytest
from harbor.models.trial import error_policy as harbor_table
from harbor.verifier import verifier as harbor_verifier

from ge_core.harbor.attempt_outcome import (
    GRADER_EXCEPTION_TYPES,
    TRANSIENT_AGENT_EXCEPTIONS,
)
from ge_core.harbor.attempt_outcome import (
    GRADING_ONLY_TYPES as ATTEMPT_OUTCOME_GRADING_ONLY_TYPES,
)
from ge_core.harbor.error_policy import (
    REWARD_VALID_TYPES,
    SE_ERROR_POLICIES,
    exhausted_budget,
    refused,
    retry_can_help,
    reward_counts,
)
from ge_core.harbor.regrade_policy import GRADING_ONLY_TYPES


def test_the_pin_reads_harbors_error_policy_table() -> None:
    """The adapter's contract at the pin; a pin that renames the table fails here."""
    policy = harbor_table.policy_for("AgentSafetyRefusalError")

    assert (policy.should_retry, policy.has_valid_reward) == (False, True)
    assert {
        name
        for name, row in harbor_table.ERROR_POLICIES.items()
        if row.has_valid_reward
    } == REWARD_VALID_TYPES


def test_se_rows_only_name_errors_harbor_lacks() -> None:
    """An SE row covers an exception Harbor never raises, so it never shadows a row."""
    assert SE_ERROR_POLICIES
    assert not set(SE_ERROR_POLICIES) & set(harbor_table.ERROR_POLICIES)


def test_automatic_retry_names_only_errors_harbor_retries() -> None:
    """SE's automatic retry may narrow Harbor's retry rows, never widen them."""
    for name in TRANSIENT_AGENT_EXCEPTIONS:
        assert harbor_table.policy_for(name).should_retry, name
        assert retry_can_help(name), name


@pytest.mark.parametrize("name", sorted(harbor_table.ERROR_POLICIES))
def test_every_harbor_row_answers_as_harbor_does(name: str) -> None:
    """Retry and reward validity are Harbor's row, name for name."""
    row = harbor_table.policy_for(name)

    assert (retry_can_help(name), reward_counts(name)) == (
        row.should_retry,
        row.has_valid_reward,
    )


def test_a_name_harbor_lacks_follows_its_unknown_row() -> None:
    """Harbor's unknown row decides an exception its table lacks (the plugin shim's
    isolation error is one); an absent exception never retries or counts."""
    unknown = harbor_table.UNKNOWN_ERROR_POLICY

    assert "EvidenceIsolationUnavailable" not in harbor_table.ERROR_POLICIES
    assert retry_can_help("EvidenceIsolationUnavailable") is unknown.should_retry
    assert reward_counts("EvidenceIsolationUnavailable") is unknown.has_valid_reward
    assert (retry_can_help(None), reward_counts(None)) == (False, False)


@pytest.mark.parametrize(
    ("name", "retries"),
    [
        ("AgentVersionTooOldError", False),
        ("UnsupportedModelParametersError", False),
        ("JudgeCliCheckFailedError", False),
        ("JudgeCliStaleError", False),
        ("AddRewardkitDirError", True),
        ("NonZeroAgentExitCodeError", True),
    ],
)
def test_retry_matches_harbor_028s_list_and_keeps_the_nonzero_exit(
    name: str, retries: bool
) -> None:
    """STA-373 option 1: 0.28's rows stop four retries, and the fork keeps a non-zero
    exit retrying (af01bd0a7), where plain 0.28 would not."""
    assert retry_can_help(name) is retries
    assert (name in harbor_table.default_retry_exclusions()) is not retries


@pytest.mark.parametrize(
    ("name", "is_refusal", "is_budget"),
    [
        ("AgentSafetyRefusalError", True, False),
        ("ContentPolicyViolationError", True, False),
        ("AgentTimeoutError", False, True),
        ("ContextLengthExceededError", False, True),
        ("OutputLengthExceededError", False, True),
        ("NonZeroAgentExitCodeError", False, False),
        ("TaskImageBuildError", False, False),
    ],
)
def test_refusal_and_budget_rows_read_from_the_row_shape(
    name: str, is_refusal: bool, is_budget: bool
) -> None:
    """0.28 has no cause column: a refusal scores 0 ungraded, and a spent budget counts
    its reward and is still graded."""
    assert (refused(name), exhausted_budget(name)) == (is_refusal, is_budget)


def test_the_budget_and_refusal_rows_are_the_reviewed_sets() -> None:
    """0.28 names no cause, so a new row that counts and grades would read as a spent
    budget; a pin move that changes either set fails here until it is reviewed."""
    rows = harbor_table.ERROR_POLICIES
    assert {name for name in rows if exhausted_budget(name)} == {
        "AgentTimeoutError",
        "ContextLengthExceededError",
        "ContextWindowExceededError",
        "OutputLengthExceededError",
        "OutputTokenExceededError",
    }
    assert {name for name in rows if refused(name)} == {
        "AgentSafetyRefusalError",
        "ContentPolicyViolationError",
    }


def test_se_image_build_rows_keep_their_retry() -> None:
    """A task image that did not build is not retried; one whose setup failed is."""
    assert retry_can_help("TaskImageBuildError") is False
    assert retry_can_help("TaskImageBuildSetupError") is True
    assert not reward_counts("TaskImageBuildSetupError")


#: The rows 0.25 marked VERIFIER_FAILED; 0.28's table has no cause column to read.
_VERIFIER_FAILURES = frozenset(
    {
        "VerifierTimeoutError",
        "RewardFileNotFoundError",
        "RewardFileEmptyError",
        "VerifierOutputParseError",
    }
)


def test_the_verifier_failures_0_25_named_stay_grader_exceptions():
    """The four rows 0.25 marked VERIFIER_FAILED stay in Harbor's table and SE's grader
    set; 0.28 names no cause, so a new verifier row does not fail this test."""
    assert set(harbor_table.ERROR_POLICIES) >= _VERIFIER_FAILURES
    assert _VERIFIER_FAILURES <= GRADER_EXCEPTION_TYPES


def test_every_harbor_verifier_exception_is_in_grading_only_types() -> None:
    """Every exception defined in `harbor.verifier.verifier` belongs to the shared
    `GRADING_ONLY_TYPES` set backing both `GRADER_EXCEPTION_TYPES` and regrades."""
    verifier_classes = {
        name
        for name, cls in inspect.getmembers(harbor_verifier, inspect.isclass)
        if cls.__module__ == harbor_verifier.__name__ and issubclass(cls, BaseException)
    }
    assert verifier_classes
    assert verifier_classes <= GRADING_ONLY_TYPES
    assert GRADING_ONLY_TYPES is ATTEMPT_OUTCOME_GRADING_ONLY_TYPES
    assert GRADING_ONLY_TYPES <= GRADER_EXCEPTION_TYPES
    assert "TaskImageBuildSetupError" in GRADING_ONLY_TYPES
    assert "RegradeError" in GRADER_EXCEPTION_TYPES
    assert "ApiUsageLimitError" in GRADER_EXCEPTION_TYPES
    assert "RegradeError" not in GRADING_ONLY_TYPES
    assert "ApiUsageLimitError" not in GRADING_ONLY_TYPES
