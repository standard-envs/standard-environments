from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

RETRYABLE_GRADING_EXCEPTIONS = frozenset(
    {"VerifierTimeoutError", "VerifierTransportError", "ApiUsageLimitError"}
)
NONRETRYABLE_AGENT_EXCEPTIONS = frozenset(
    {"AgentAuthenticationError", "AgentSafetyRefusalError", "ModelNotFoundError"}
)


class RetryDisposition(StrEnum):
    RETRY_ELIGIBLE = "retry_eligible"
    NOT_RETRYABLE = "not_retryable"
    FAIL_FAST = "fail_fast"


class SystemErrorKind(StrEnum):
    RATE_LIMIT = "rate_limit"
    TRANSIENT_PROVIDER_5XX = "transient_provider_5xx"
    SANDBOX_STARTUP_LOSS = "sandbox_startup_loss"
    WORKER_LEASE_LOSS = "worker_lease_loss"
    AUTHENTICATION_FAILURE = "authentication_failure"
    CONFIGURATION_FAILURE = "configuration_failure"
    SCHEMA_FAILURE = "schema_failure"
    TASK_CONTRACT_FAILURE = "task_contract_failure"


_RETRY_ELIGIBLE_SYSTEM_ERRORS = frozenset(
    {
        SystemErrorKind.RATE_LIMIT,
        SystemErrorKind.TRANSIENT_PROVIDER_5XX,
        SystemErrorKind.SANDBOX_STARTUP_LOSS,
        SystemErrorKind.WORKER_LEASE_LOSS,
    }
)
_FAIL_FAST_SYSTEM_ERRORS = frozenset(
    {
        SystemErrorKind.AUTHENTICATION_FAILURE,
        SystemErrorKind.CONFIGURATION_FAILURE,
        SystemErrorKind.SCHEMA_FAILURE,
        SystemErrorKind.TASK_CONTRACT_FAILURE,
    }
)


@dataclass(frozen=True, slots=True)
class SystemError:
    kind: SystemErrorKind


class TerminalOutcomeKind(StrEnum):
    MODEL_FAILURE = "model_failure"
    VALID_ZERO_SCORE = "valid_zero_score"
    VERIFIER_REJECTION = "verifier_rejection"
    CANCELLED = "cancelled"
    COMPLETED_UNSCORED = "completed_unscored"


@dataclass(frozen=True, slots=True)
class TerminalOutcome:
    kind: TerminalOutcomeKind


type RetryOutcome = SystemError | TerminalOutcome
type RetryReason = SystemErrorKind | TerminalOutcomeKind


@dataclass(frozen=True, slots=True)
class RetryClassification:
    disposition: RetryDisposition
    reason: RetryReason


def _classify_system_error(kind: SystemErrorKind) -> RetryDisposition:
    if kind in _RETRY_ELIGIBLE_SYSTEM_ERRORS:
        return RetryDisposition.RETRY_ELIGIBLE
    if kind in _FAIL_FAST_SYSTEM_ERRORS:
        return RetryDisposition.FAIL_FAST
    raise ValueError(f"unclassified system error kind: {kind.value}")


def classify_retry_outcome(outcome: RetryOutcome) -> RetryClassification:
    if not isinstance(outcome, (SystemError, TerminalOutcome)):
        raise TypeError("retry classification requires a typed retry outcome")
    if (
        isinstance(outcome, SystemError)
        and not isinstance(outcome.kind, SystemErrorKind)
    ) or (
        isinstance(outcome, TerminalOutcome)
        and not isinstance(outcome.kind, TerminalOutcomeKind)
    ):
        raise TypeError("retry classification requires a typed retry reason")
    return RetryClassification(
        disposition=(
            _classify_system_error(outcome.kind)
            if isinstance(outcome, SystemError)
            else RetryDisposition.NOT_RETRYABLE
        ),
        reason=outcome.kind,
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
