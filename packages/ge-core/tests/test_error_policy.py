"""SE reads Harbor's error policy table at the pin and keeps no list of its own."""

from __future__ import annotations

import pytest
from harbor.models.trial import error_policy as harbor_table

from ge_core.harbor.attempt_outcome import (
    GRADER_EXCEPTION_TYPES,
    TRANSIENT_AGENT_EXCEPTIONS,
)
from ge_core.harbor.error_policy import (
    REWARD_VALID_TYPES,
    SE_ERROR_POLICIES,
    retry_can_help,
    reward_counts,
)


def test_the_pin_reads_harbors_error_policy_table() -> None:
    """The adapter's contract at the pin; a pin that renames the table fails here."""
    policy = harbor_table.policy_for("AgentSafetyRefusalError")

    assert (policy.retry, policy.reward_valid) == (False, True)
    assert {
        name for name, row in harbor_table.ERROR_POLICIES.items() if row.reward_valid
    } == REWARD_VALID_TYPES


def test_se_rows_only_name_errors_harbor_lacks() -> None:
    """An SE row covers an exception Harbor never raises, so it never shadows a row."""
    assert SE_ERROR_POLICIES
    assert not set(SE_ERROR_POLICIES) & set(harbor_table.ERROR_POLICIES)


def test_automatic_retry_names_only_errors_harbor_retries() -> None:
    """SE's automatic retry may narrow Harbor's retry rows, never widen them."""
    for name in TRANSIENT_AGENT_EXCEPTIONS:
        assert harbor_table.policy_for(name).retry, name
        assert retry_can_help(name), name


@pytest.mark.parametrize("name", sorted(harbor_table.ERROR_POLICIES))
def test_every_harbor_row_answers_as_harbor_does(name: str) -> None:
    """Retry and reward validity are Harbor's row, name for name."""
    row = harbor_table.policy_for(name)

    assert (retry_can_help(name), reward_counts(name)) == (row.retry, row.reward_valid)


def test_a_name_harbor_lacks_follows_its_unknown_row() -> None:
    """Harbor's unknown row decides an exception its table lacks (the fork's stale-judge
    error is one); an absent exception never retries or counts."""
    unknown = harbor_table.UNKNOWN_ERROR_POLICY

    assert retry_can_help("JudgeCliStaleError") is unknown.retry
    assert reward_counts("JudgeCliStaleError") is unknown.reward_valid
    assert (retry_can_help(None), reward_counts(None)) == (False, False)


def test_se_image_build_rows_keep_their_retry() -> None:
    """A task image that did not build is not retried; one whose setup failed is."""
    assert retry_can_help("TaskImageBuildError") is False
    assert retry_can_help("TaskImageBuildSetupError") is True
    assert not reward_counts("TaskImageBuildSetupError")


def test_every_harbor_verifier_failure_is_a_grader_exception():
    """A pin adding a VERIFIER_FAILED row fails here until the grader set names it."""
    verifier_failures = {
        name
        for name, row in harbor_table.ERROR_POLICIES.items()
        if row.cause is harbor_table.FailureCause.VERIFIER_FAILED
    }
    assert verifier_failures
    assert verifier_failures <= GRADER_EXCEPTION_TYPES
