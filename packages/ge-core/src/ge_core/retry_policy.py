from __future__ import annotations

from collections.abc import Iterable

RETRYABLE_GRADING_EXCEPTIONS = frozenset(
    {"VerifierTimeoutError", "VerifierTransportError", "ApiUsageLimitError"}
)
NONRETRYABLE_AGENT_EXCEPTIONS = frozenset(
    {"AgentAuthenticationError", "AgentSafetyRefusalError", "ModelNotFoundError"}
)


def grading_failure_is_retryable(
    exception_type: str | None, *, reward_error: bool
) -> bool:
    return reward_error or exception_type in RETRYABLE_GRADING_EXCEPTIONS


def agent_failure_is_retryable(exception_types: Iterable[str | None]) -> bool:
    values = tuple(exception_types)
    return bool(values) and not any(
        value in NONRETRYABLE_AGENT_EXCEPTIONS for value in values
    )
