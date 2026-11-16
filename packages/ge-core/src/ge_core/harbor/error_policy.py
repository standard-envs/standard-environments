"""Harbor's pinned error policy table, read in one place (issue 1863): its row says
whether a retry helps and a reward counts; SE adds rows only for its own exceptions."""

from __future__ import annotations

from harbor.models.trial.error_policy import (
    ERROR_POLICIES,
    ErrorPolicy,
    FailureCause,
    policy_for,
)

#: SE's task image exceptions (`ge_core.harbor.image_build`); Harbor never raises them.
SE_ERROR_POLICIES: dict[str, ErrorPolicy] = {
    "TaskImageBuildError": ErrorPolicy(
        FailureCause.SANDBOX_FAILED, retry=False, grade=False
    ),
    "TaskImageBuildSetupError": ErrorPolicy(
        FailureCause.SANDBOX_FAILED, retry=True, grade=False
    ),
}

#: Exceptions whose reward counts: the agent exhausted its budget or refused the task.
REWARD_VALID_TYPES = frozenset(
    name
    for name, row in {**ERROR_POLICIES, **SE_ERROR_POLICIES}.items()
    if row.reward_valid
)


def error_policy(exception_type: str) -> ErrorPolicy:
    """SE's row for its own exception, else Harbor's (its unknown row for any other)."""
    return SE_ERROR_POLICIES.get(exception_type) or policy_for(exception_type)


def retry_can_help(exception_type: str | None) -> bool:
    """Whether a retry can clear *exception_type*, as its row says; None never does."""
    return exception_type is not None and error_policy(exception_type).retry


def reward_counts(exception_type: str | None) -> bool:
    """Whether a reward recorded beside *exception_type* counts, as its row says."""
    return exception_type is not None and error_policy(exception_type).reward_valid


def refused(exception_type: str | None) -> bool:
    """Whether *exception_type* is the agent refusing the task, as its row says."""
    return (
        exception_type is not None
        and error_policy(exception_type).cause is FailureCause.AGENT_REFUSED_TASK
    )
