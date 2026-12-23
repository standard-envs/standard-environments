from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum

from ge_core.harbor.error_policy import retry_can_help

#: `harbor.trial.regrade` refusing a record it cannot grade with a task version.
REGRADE_ERROR = "RegradeError"


class RetryDisposition(StrEnum):
    RETRY_ELIGIBLE = "retry_eligible"
    NOT_RETRYABLE = "not_retryable"
    FAIL_FAST = "fail_fast"


class SystemErrorKind(StrEnum):
    RATE_LIMIT = "rate_limit"
    TRANSIENT_PROVIDER_5XX = "transient_provider_5xx"
    SANDBOX_STARTUP_LOSS = "sandbox_startup_loss"
    WORKER_LEASE_LOSS = "worker_lease_loss"
    CAPACITY_UNAVAILABLE = "capacity_unavailable"
    # 445: any failed run an operator asks to rerun; never an automatic reason.
    PLATFORM_FAILURE = "platform_failure"
    # A trial of a succeeded job that raised or failed to grade; operator-only.
    VOID_TRIAL = "void_trial"
    # A trial its group's cancel stopped; rerun only by retrying that group.
    CANCELLED_TRIAL = "cancelled_trial"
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
        SystemErrorKind.CAPACITY_UNAVAILABLE,
        SystemErrorKind.PLATFORM_FAILURE,
        SystemErrorKind.VOID_TRIAL,
        SystemErrorKind.CANCELLED_TRIAL,
    }
)
#: The one declaration of what an operator may rerun, in enum order. The API enum,
#: the ORM check and the web list are each held to it by a contract test (445).
OPERATOR_RETRYABLE_SYSTEM_ERRORS = tuple(
    kind for kind in SystemErrorKind if kind in _RETRY_ELIGIBLE_SYSTEM_ERRORS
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


class RetryScheduleReason(StrEnum):
    SCHEDULED = "scheduled"
    OUTCOME_FAIL_FAST = "outcome_fail_fast"
    OUTCOME_NOT_RETRYABLE = "outcome_not_retryable"
    RETRY_COUNT_EXHAUSTED = "retry_count_exhausted"
    SPEND_CEILING_EXCEEDED = "spend_ceiling_exceeded"
    SCHEDULE_WINDOW_EXCEEDED = "schedule_window_exceeded"


@dataclass(frozen=True, slots=True)
class RetryScheduleDecision:
    reason: RetryScheduleReason
    outcome_reason: RetryReason
    delay: timedelta | None
    next_attempt_at: datetime | None


def _microseconds(value: timedelta) -> int:
    return ((value.days * 86_400) + value.seconds) * 1_000_000 + value.microseconds


def _require_spend(value: Decimal, field: str) -> None:
    if not isinstance(value, Decimal):
        raise TypeError(f"{field} must be a finite non-negative Decimal")
    if not value.is_finite() or value < 0:
        raise ValueError(f"{field} must be a finite non-negative Decimal")


def _sum_exceeds(left: Decimal, right: Decimal, ceiling: Decimal) -> bool:
    left_numerator, left_denominator = left.as_integer_ratio()
    right_numerator, right_denominator = right.as_integer_ratio()
    ceiling_numerator, ceiling_denominator = ceiling.as_integer_ratio()
    sum_numerator = (
        left_numerator * right_denominator + right_numerator * left_denominator
    )
    return sum_numerator * ceiling_denominator > (
        ceiling_numerator * left_denominator * right_denominator
    )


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


def decide_retry_schedule(
    classification: RetryClassification,
    *,
    retry_attempt_count: int,
    max_retries: int,
    cumulative_spend_usd: Decimal,
    estimated_next_spend_usd: Decimal,
    spend_ceiling_usd: Decimal | None,
    base_delay: timedelta,
    max_delay: timedelta,
    jitter: timedelta,
    now: datetime,
    provider_retry_after: timedelta | None = None,
) -> RetryScheduleDecision:
    if not isinstance(classification, RetryClassification) or not isinstance(
        classification.disposition, RetryDisposition
    ):
        raise TypeError("scheduler requires a typed retry classification")
    if not isinstance(classification.reason, (SystemErrorKind, TerminalOutcomeKind)):
        raise TypeError("scheduler requires a typed retry classification reason")
    if isinstance(classification.reason, TerminalOutcomeKind):
        expected_disposition = RetryDisposition.NOT_RETRYABLE
    else:
        expected_disposition = _classify_system_error(classification.reason)
    if classification.disposition is not expected_disposition:
        raise ValueError("inconsistent retry classification")
    if type(retry_attempt_count) is not int or retry_attempt_count < 0:
        raise ValueError("retry_attempt_count must be a non-negative integer")
    if type(max_retries) is not int or max_retries < 0:
        raise ValueError("max_retries must be a non-negative integer")
    _require_spend(cumulative_spend_usd, "cumulative_spend_usd")
    _require_spend(estimated_next_spend_usd, "estimated_next_spend_usd")
    # An operator retry carries no ceiling, and then there is no spend check.
    if spend_ceiling_usd is not None:
        _require_spend(spend_ceiling_usd, "spend_ceiling_usd")
    if not isinstance(base_delay, timedelta):
        raise TypeError("base_delay must be a timedelta")
    if base_delay <= timedelta(0):
        raise ValueError("base_delay must be positive")
    if not isinstance(max_delay, timedelta):
        raise TypeError("max_delay must be a timedelta")
    if max_delay < base_delay:
        raise ValueError("max_delay must be at least base_delay")
    if not isinstance(jitter, timedelta):
        raise TypeError("jitter must be a timedelta")
    if jitter < timedelta(0):
        raise ValueError("jitter must be non-negative")
    if provider_retry_after is not None:
        if not isinstance(provider_retry_after, timedelta):
            raise TypeError("provider_retry_after must be a timedelta")
        if provider_retry_after < timedelta(0):
            raise ValueError("provider_retry_after must be non-negative")
    if not isinstance(now, datetime):
        raise TypeError("now must be a datetime")
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    if classification.disposition is RetryDisposition.FAIL_FAST:
        return RetryScheduleDecision(
            RetryScheduleReason.OUTCOME_FAIL_FAST,
            classification.reason,
            None,
            None,
        )
    if classification.disposition is RetryDisposition.NOT_RETRYABLE:
        return RetryScheduleDecision(
            RetryScheduleReason.OUTCOME_NOT_RETRYABLE,
            classification.reason,
            None,
            None,
        )
    if retry_attempt_count >= max_retries:
        return RetryScheduleDecision(
            RetryScheduleReason.RETRY_COUNT_EXHAUSTED,
            classification.reason,
            None,
            None,
        )
    if spend_ceiling_usd is not None and _sum_exceeds(
        cumulative_spend_usd,
        estimated_next_spend_usd,
        spend_ceiling_usd,
    ):
        return RetryScheduleDecision(
            RetryScheduleReason.SPEND_CEILING_EXCEEDED,
            classification.reason,
            None,
            None,
        )
    maximum = _microseconds(max_delay)
    exponent = min(retry_attempt_count, maximum.bit_length())
    backoff = min(maximum, _microseconds(base_delay) << exponent)
    delay_microseconds = min(maximum, backoff + _microseconds(jitter))
    if provider_retry_after is not None:
        delay_microseconds = max(
            delay_microseconds, _microseconds(provider_retry_after)
        )
    delay = timedelta(microseconds=delay_microseconds)
    try:
        next_attempt_at = (now.astimezone(UTC) + delay).astimezone(now.tzinfo)
    except OverflowError:
        return RetryScheduleDecision(
            RetryScheduleReason.SCHEDULE_WINDOW_EXCEEDED,
            classification.reason,
            None,
            None,
        )
    return RetryScheduleDecision(
        reason=RetryScheduleReason.SCHEDULED,
        outcome_reason=classification.reason,
        delay=delay,
        next_attempt_at=next_attempt_at,
    )


@dataclass(frozen=True, slots=True)
class RetryPolicyRow:
    """182: one declarative row per infrastructure-failure reason."""

    kind: SystemErrorKind
    stages: frozenset[str]
    automatic: bool
    #: The automatic retry may still replace a one-slot run that kept its failed
    #: trial: for a failure that clears by itself, not one a rerun would repeat.
    after_trial: bool = False
    #: The named phase could not start, so its output was not replaced.
    pre_start: bool = False
    #: A saved environment setup error can precede all agent and verifier work.
    empty_setup_exception: str | None = None


#: 182 scope item 1 -- the single retry-policy registry API and worker both
#: consult. A runner may only narrow this (report a reason non-retryable);
#: it never widens a reason the registry does not carry.
RETRY_POLICY_REGISTRY: dict[str, RetryPolicyRow] = {
    "rate_limit": RetryPolicyRow(
        SystemErrorKind.RATE_LIMIT, frozenset({"agent"}), automatic=True
    ),
    "gateway_transport": RetryPolicyRow(
        SystemErrorKind.TRANSIENT_PROVIDER_5XX, frozenset({"agent"}), automatic=True
    ),
    # A provider 5xx or dropped stream that ended the agent's run.
    "provider_unavailable": RetryPolicyRow(
        SystemErrorKind.TRANSIENT_PROVIDER_5XX,
        frozenset({"agent"}),
        automatic=True,
        after_trial=True,
    ),
    "runner_transport": RetryPolicyRow(
        SystemErrorKind.SANDBOX_STARTUP_LOSS, frozenset({"agent"}), automatic=True
    ),
    "prelaunch_cleanup": RetryPolicyRow(
        SystemErrorKind.WORKER_LEASE_LOSS, frozenset({"agent"}), automatic=True
    ),
    "bundle_unavailable": RetryPolicyRow(
        SystemErrorKind.SANDBOX_STARTUP_LOSS, frozenset({"agent"}), automatic=True
    ),
    "spot_preempted": RetryPolicyRow(
        SystemErrorKind.CAPACITY_UNAVAILABLE,
        frozenset({"agent", "grader"}),
        automatic=True,
        after_trial=True,
    ),
    # 182: capacity timeouts, agent or grader phase (2026-09-05 launch 14e197cc).
    "capacity_unavailable": RetryPolicyRow(
        SystemErrorKind.CAPACITY_UNAVAILABLE,
        frozenset({"agent", "grader"}),
        automatic=True,
        pre_start=True,
    ),
    # 180/183: a globally quota-paced expiry and a prompt no-capacity refusal.
    "capacity_unavailable_quota_paced": RetryPolicyRow(
        SystemErrorKind.CAPACITY_UNAVAILABLE,
        frozenset({"agent", "grader"}),
        automatic=True,
        pre_start=True,
    ),
    "placement_no_capacity": RetryPolicyRow(
        SystemErrorKind.CAPACITY_UNAVAILABLE,
        frozenset({"agent", "grader"}),
        automatic=True,
        pre_start=True,
    ),
    # 229: no lane produces this since the AWS Batch lane's retirement (2026-10-02);
    # the row stays so a retained job carrying it still classifies.
    "grader_capacity_unavailable": RetryPolicyRow(
        SystemErrorKind.CAPACITY_UNAVAILABLE, frozenset({"grader"}), automatic=True
    ),
    "task_image_build_setup_failed": RetryPolicyRow(
        SystemErrorKind.SANDBOX_STARTUP_LOSS,
        frozenset({"agent", "grader"}),
        automatic=True,
        empty_setup_exception="TaskImageBuildSetupError",
    ),
    # 423: an admission-started Studio load that failed or hung; the group's
    # frozen retry budget bounds the automatic retries.
    "studio_load_failed": RetryPolicyRow(
        SystemErrorKind.SANDBOX_STARTUP_LOSS, frozenset({"agent"}), automatic=True
    ),
    "startup_timeout": RetryPolicyRow(
        SystemErrorKind.SANDBOX_STARTUP_LOSS,
        frozenset({"agent", "grader"}),
        automatic=True,
    ),
    # A Batch grader under limits lowered below the task's declaration that was
    # OOM-killed, timed out or went unwatched (2026-11-01): its output regrades.
    "grader_lowered_limit_failure": RetryPolicyRow(
        SystemErrorKind.CAPACITY_UNAVAILABLE, frozenset({"grader"}), automatic=True
    ),
    # A Batch agent phase whose artifact copy failed (a full boot disk, 2026-12-01) is
    # ungradable, and a same-size rerun would likely fail; USER_PAID_REASONS bills it.
    "artifact_collection_failed": RetryPolicyRow(
        SystemErrorKind.PLATFORM_FAILURE, frozenset({"agent"}), automatic=False
    ),
}


_KINDS_BY_NAME: dict[str, RetryReason] = {
    str(kind): kind for kind in (*SystemErrorKind, *TerminalOutcomeKind)
}


def failure_kind(failure_reason: str | None) -> RetryReason | None:
    """The kind a recorded failure reason names: its registry row's, else the
    kind of that name."""
    row = RETRY_POLICY_REGISTRY.get(failure_reason or "")
    return row.kind if row is not None else _KINDS_BY_NAME.get(failure_reason or "")


def retry_policy_row(
    failure_reason: str | None, failure_stage: str | None
) -> RetryPolicyRow | None:
    """The registry row for a reason at a stage, or None if it names neither."""
    row = RETRY_POLICY_REGISTRY.get(failure_reason or "")
    if row is None or (failure_stage or "") not in row.stages:
        return None
    return row


#: Attempt phases (166) in the job's failure-stage vocabulary.
ATTEMPT_PHASE_STAGE = {"agent": "agent", "verifier": "grader"}


def retries_automatically(code: str, phase: str) -> bool:
    """Whether a failed attempt's code, in its phase, has an automatic registry row."""
    row = retry_policy_row(code, ATTEMPT_PHASE_STAGE.get(phase, phase))
    return row is not None and row.automatic


def retryable_per_policy(
    failure_reason: str | None,
    failure_stage: str | None,
    runner_reported_retryable: bool | None,
) -> bool:
    """182: the registry decides retryability; a runner may only narrow it."""
    return (
        retry_policy_row(failure_reason, failure_stage) is not None
        and runner_reported_retryable is True
    )


def grading_failure_is_retryable(
    exception_type: str | None, *, reward_error: bool
) -> bool:
    """A judge's reward error retries; a grader exception retries as its row says."""
    # Review (1863, wider grader retry): by design (D3). A one-machine non-zero exit
    # reaches this as `grader_exception` and retries, as the same exit does on the
    # split lane; VerifierTimeoutError, whose row says no retry, no longer does.
    return reward_error or retry_can_help(exception_type)


def agent_failure_is_retryable(exception_types: Iterable[str | None]) -> bool:
    """Failed agent trials retry unless one recorded an exception Harbor won't retry."""
    # Review (1863, a failed timeout not retried): by design (D3), Harbor's row says
    # a retry won't help; Retry failed still reruns any failed run (445).
    values = tuple(exception_types)
    return bool(values) and not any(
        value is not None and not retry_can_help(value) for value in values
    )
