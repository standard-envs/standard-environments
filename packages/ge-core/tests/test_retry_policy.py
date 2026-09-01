from __future__ import annotations

import pytest

from ge_core.retry_policy import (
    RetryDisposition,
    SystemError,
    SystemErrorKind,
    TerminalOutcome,
    TerminalOutcomeKind,
    classify_retry_outcome,
)


@pytest.mark.parametrize(
    "kind",
    [
        SystemErrorKind.RATE_LIMIT,
        SystemErrorKind.TRANSIENT_PROVIDER_5XX,
        SystemErrorKind.SANDBOX_STARTUP_LOSS,
        SystemErrorKind.WORKER_LEASE_LOSS,
    ],
)
def test_typed_transient_system_errors_are_retry_eligible(
    kind: SystemErrorKind,
) -> None:
    classification = classify_retry_outcome(SystemError(kind=kind))

    assert classification.disposition is RetryDisposition.RETRY_ELIGIBLE
    assert classification.reason is kind


@pytest.mark.parametrize(
    "kind",
    [
        TerminalOutcomeKind.MODEL_FAILURE,
        TerminalOutcomeKind.VALID_ZERO_SCORE,
        TerminalOutcomeKind.VERIFIER_REJECTION,
        TerminalOutcomeKind.CANCELLED,
        TerminalOutcomeKind.COMPLETED_UNSCORED,
    ],
)
def test_terminal_evidence_outcomes_are_not_automatically_retried(
    kind: TerminalOutcomeKind,
) -> None:
    classification = classify_retry_outcome(TerminalOutcome(kind=kind))

    assert classification.disposition is RetryDisposition.NOT_RETRYABLE
    assert classification.reason is kind


@pytest.mark.parametrize(
    "kind",
    [
        SystemErrorKind.AUTHENTICATION_FAILURE,
        SystemErrorKind.CONFIGURATION_FAILURE,
        SystemErrorKind.SCHEMA_FAILURE,
        SystemErrorKind.TASK_CONTRACT_FAILURE,
    ],
)
def test_permanent_system_errors_fail_fast(kind: SystemErrorKind) -> None:
    classification = classify_retry_outcome(SystemError(kind=kind))

    assert classification.disposition is RetryDisposition.FAIL_FAST
    assert classification.reason is kind


@pytest.mark.parametrize(
    "untyped",
    [
        "RateLimitError",
        RuntimeError("rate limit from transient provider 503"),
    ],
)
def test_classifier_rejects_exception_strings_and_objects(untyped: object) -> None:
    with pytest.raises(TypeError, match="typed retry outcome"):
        classify_retry_outcome(untyped)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "untyped",
    [
        SystemError(kind="rate_limit"),  # type: ignore[arg-type]
        TerminalOutcome(kind="model_failure"),  # type: ignore[arg-type]
    ],
)
def test_classifier_rejects_string_reason_inside_typed_wrapper(
    untyped: SystemError | TerminalOutcome,
) -> None:
    with pytest.raises(TypeError, match="typed retry reason"):
        classify_retry_outcome(untyped)
