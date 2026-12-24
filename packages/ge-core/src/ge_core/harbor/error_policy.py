"""Harbor's pinned error policy table, read in one place (issue 1863): its row says
whether a retry helps and a reward counts; SE adds rows only for its own exceptions."""

from __future__ import annotations

from harbor.models.trial.error_policy import ERROR_POLICIES, ErrorPolicy, policy_for

#: SE's task image exceptions (`ge_core.harbor.image_build`); Harbor never raises them.
SE_ERROR_POLICIES: dict[str, ErrorPolicy] = {
    "TaskImageBuildError": ErrorPolicy(
        should_retry=False, should_grade=False, has_valid_reward=False
    ),
    "TaskImageBuildSetupError": ErrorPolicy(
        should_retry=True, should_grade=False, has_valid_reward=False
    ),
}

#: Exceptions whose reward counts: the agent exhausted its budget or refused the task.
REWARD_VALID_TYPES = frozenset(
    name
    for name, row in {**ERROR_POLICIES, **SE_ERROR_POLICIES}.items()
    if row.has_valid_reward
)

#: Rows whose name leaves open whose fault it was: a bare exit or provider error, a
#: request the provider refused, and memory, which the agent's own work can fill.
UNTOLD_CAUSE_TYPES = frozenset(
    {
        "NonZeroAgentExitCodeError",
        "ApiError",
        "UnknownApiError",
        "APIError",
        "BadRequestError",
        "UnprocessableEntityError",
        "MemoryLimitExceededError",
        "SandboxLikelyOutOfMemoryError",
    }
)


def error_policy(exception_type: str) -> ErrorPolicy:
    """SE's row for its own exception, else Harbor's (its unknown row for any other)."""
    return SE_ERROR_POLICIES.get(exception_type) or policy_for(exception_type)


def retry_can_help(exception_type: str | None) -> bool:
    """Whether a retry can clear *exception_type*, as its row says; None never does."""
    return exception_type is not None and error_policy(exception_type).should_retry


def reward_counts(exception_type: str | None) -> bool:
    """Whether a reward recorded beside *exception_type* counts, as its row says."""
    return exception_type is not None and error_policy(exception_type).has_valid_reward


def refused(exception_type: str | None) -> bool:
    """Whether *exception_type* is the agent refusing the task: its row scores 0
    ungraded."""
    return (
        exception_type is not None
        and error_policy(exception_type).ungraded_reward is not None
    )


def exhausted_budget(exception_type: str) -> bool:
    """Whether *exception_type* is the agent spending its budget: its reward counts
    and the verifier still grades (a timeout, or a context or output limit)."""
    row = error_policy(exception_type)
    return row.has_valid_reward and row.should_grade


def platform_ended(exception_type: str | None) -> bool:
    """Whether *exception_type* names a cause outside the agent: a Harbor row whose
    reward does not count, or `OSError`, the host refusing to launch the agent."""
    # Review findings do not hold: litellm's `BudgetExceededError` is the provider
    # account's budget, which Harbor also files as a usage limit; unsupported parameters
    # come from the run's settings; and an abort the provider may choose (a 429, a cut
    # stream) is still not the agent's: Harbor's table does not count its reward.
    return exception_type == "OSError" or (
        exception_type in ERROR_POLICIES
        and exception_type not in UNTOLD_CAUSE_TYPES
        and not reward_counts(exception_type)
    )
