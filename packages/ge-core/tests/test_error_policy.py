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
    exhausted_budget,
    refused,
    retry_can_help,
    reward_counts,
)
from ge_core.harbor.errors import (
    ORACLE_AGENT,
    SOLUTION_EXIT_ERROR,
    without_solution_exit,
)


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


def test_the_oracle_exit_names_are_harbors() -> None:
    """The CLI gate reads these without Harbor installed; a pin that renames the oracle
    or stops raising its exit error fails here, so the 0.25 rule is reviewed."""
    import inspect

    from harbor.agents import oracle
    from harbor.agents.installed.base import NonZeroAgentExitCodeError
    from harbor.models.agent.name import AgentName

    assert AgentName.ORACLE.value == ORACLE_AGENT
    assert NonZeroAgentExitCodeError.__name__ == SOLUTION_EXIT_ERROR
    assert f"raise {SOLUTION_EXIT_ERROR}" in inspect.getsource(oracle)


def test_an_oracle_steps_exit_is_cleared_and_other_errors_stay() -> None:
    """A step's oracle exit is no exception; another step's error and another agent's
    exit are kept as Harbor recorded them."""
    exit_error = {"exception_type": SOLUTION_EXIT_ERROR, "exception_message": "exit 3"}
    other = {"exception_type": "AgentTimeoutError", "exception_message": "slow"}
    trial = {
        "agent_info": {"name": "oracle"},
        "exception_info": None,
        "step_results": [{"exception_info": exit_error}, {"exception_info": other}],
    }

    cleared = without_solution_exit(trial)

    assert [step["exception_info"] for step in cleared["step_results"]] == [None, other]
    assert trial["step_results"][0]["exception_info"] == exit_error
    installed = {"agent_info": {"name": "claude-code"}, "exception_info": exit_error}
    assert without_solution_exit(installed) == installed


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
