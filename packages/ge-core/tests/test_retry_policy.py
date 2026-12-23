from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from ge_core.retry_policy import (
    RETRY_POLICY_REGISTRY,
    RetryClassification,
    RetryDisposition,
    RetryScheduleReason,
    SystemError,
    SystemErrorKind,
    TerminalOutcome,
    TerminalOutcomeKind,
    classify_retry_outcome,
    decide_retry_schedule,
    retry_policy_row,
    retryable_per_policy,
)


@pytest.mark.parametrize(
    "kind",
    [
        SystemErrorKind.RATE_LIMIT,
        SystemErrorKind.TRANSIENT_PROVIDER_5XX,
        SystemErrorKind.SANDBOX_STARTUP_LOSS,
        SystemErrorKind.WORKER_LEASE_LOSS,
        SystemErrorKind.CAPACITY_UNAVAILABLE,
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


def test_eligible_first_retry_uses_explicit_jitter_and_current_time() -> None:
    now = datetime(2026, 8, 31, 12, 0, tzinfo=UTC)
    classification = RetryClassification(
        RetryDisposition.RETRY_ELIGIBLE,
        SystemErrorKind.RATE_LIMIT,
    )

    decision = decide_retry_schedule(
        classification,
        retry_attempt_count=0,
        max_retries=3,
        cumulative_spend_usd=Decimal("1.00"),
        estimated_next_spend_usd=Decimal("0.25"),
        spend_ceiling_usd=Decimal("2.00"),
        base_delay=timedelta(seconds=10),
        max_delay=timedelta(minutes=5),
        jitter=timedelta(seconds=2),
        now=now,
    )

    assert decision.reason is RetryScheduleReason.SCHEDULED
    assert decision.delay == timedelta(seconds=12)
    assert decision.next_attempt_at == now + timedelta(seconds=12)
    assert decision.outcome_reason is SystemErrorKind.RATE_LIMIT


@pytest.mark.parametrize(
    ("retry_attempt_count", "expected_delay"),
    [
        (1, timedelta(seconds=20)),
        (2, timedelta(seconds=40)),
    ],
)
def test_ordinary_attempts_use_uncapped_exponential_backoff(
    retry_attempt_count: int,
    expected_delay: timedelta,
) -> None:
    decision = decide_retry_schedule(
        RetryClassification(
            RetryDisposition.RETRY_ELIGIBLE,
            SystemErrorKind.RATE_LIMIT,
        ),
        retry_attempt_count=retry_attempt_count,
        max_retries=3,
        cumulative_spend_usd=Decimal("0"),
        estimated_next_spend_usd=Decimal("0"),
        spend_ceiling_usd=Decimal("1"),
        base_delay=timedelta(seconds=10),
        max_delay=timedelta(minutes=5),
        jitter=timedelta(0),
        now=datetime(2026, 8, 31, 12, 0, tzinfo=UTC),
    )

    assert decision.delay == expected_delay


def test_exponential_backoff_caps_safely_for_an_enormous_attempt_count() -> None:
    now = datetime(2026, 8, 31, 12, 0, tzinfo=UTC)
    classification = RetryClassification(
        RetryDisposition.RETRY_ELIGIBLE,
        SystemErrorKind.WORKER_LEASE_LOSS,
    )

    decision = decide_retry_schedule(
        classification,
        retry_attempt_count=10**100,
        max_retries=10**101,
        cumulative_spend_usd=Decimal("0"),
        estimated_next_spend_usd=Decimal("0"),
        spend_ceiling_usd=Decimal("1"),
        base_delay=timedelta(seconds=10),
        max_delay=timedelta(minutes=5),
        jitter=timedelta(seconds=30),
        now=now,
    )

    assert decision.delay == timedelta(minutes=5)
    assert decision.next_attempt_at == now + timedelta(minutes=5)


def test_provider_retry_after_is_a_floor_even_above_the_local_cap() -> None:
    now = datetime(2026, 8, 31, 12, 0, tzinfo=UTC)
    classification = RetryClassification(
        RetryDisposition.RETRY_ELIGIBLE,
        SystemErrorKind.RATE_LIMIT,
    )

    decision = decide_retry_schedule(
        classification,
        retry_attempt_count=1,
        max_retries=3,
        cumulative_spend_usd=Decimal("0"),
        estimated_next_spend_usd=Decimal("0"),
        spend_ceiling_usd=Decimal("1"),
        base_delay=timedelta(seconds=10),
        max_delay=timedelta(minutes=5),
        jitter=timedelta(seconds=2),
        now=now,
        provider_retry_after=timedelta(minutes=10),
    )

    assert decision.delay == timedelta(minutes=10)
    assert decision.next_attempt_at == now + timedelta(minutes=10)


@pytest.mark.parametrize(
    "now",
    [
        datetime(2026, 11, 1, 1, 30, tzinfo=ZoneInfo("America/New_York")),
        datetime(2026, 3, 8, 1, 30, tzinfo=ZoneInfo("America/New_York")),
    ],
)
def test_schedule_delay_is_elapsed_time_across_dst_transitions(now: datetime) -> None:
    decision = decide_retry_schedule(
        RetryClassification(
            RetryDisposition.RETRY_ELIGIBLE,
            SystemErrorKind.RATE_LIMIT,
        ),
        retry_attempt_count=0,
        max_retries=3,
        cumulative_spend_usd=Decimal("0"),
        estimated_next_spend_usd=Decimal("0"),
        spend_ceiling_usd=Decimal("1"),
        base_delay=timedelta(hours=2),
        max_delay=timedelta(hours=2),
        jitter=timedelta(0),
        now=now,
    )

    assert decision.delay == timedelta(hours=2)
    assert decision.next_attempt_at is not None
    assert (
        decision.next_attempt_at.astimezone(UTC) - now.astimezone(UTC) == decision.delay
    )
    assert decision.next_attempt_at.tzinfo is now.tzinfo


@pytest.mark.parametrize("delay_source", ["local", "provider_retry_after"])
def test_unrepresentable_schedule_window_fails_closed(delay_source: str) -> None:
    maximum = timedelta.max if delay_source == "local" else timedelta(minutes=5)
    provider_retry_after = (
        timedelta.max if delay_source == "provider_retry_after" else None
    )

    decision = decide_retry_schedule(
        RetryClassification(
            RetryDisposition.RETRY_ELIGIBLE,
            SystemErrorKind.RATE_LIMIT,
        ),
        retry_attempt_count=0,
        max_retries=3,
        cumulative_spend_usd=Decimal("0"),
        estimated_next_spend_usd=Decimal("0"),
        spend_ceiling_usd=Decimal("1"),
        base_delay=maximum,
        max_delay=maximum,
        jitter=timedelta(0),
        now=datetime(2026, 8, 31, 12, 0, tzinfo=UTC),
        provider_retry_after=provider_retry_after,
    )

    assert decision.reason is RetryScheduleReason.SCHEDULE_WINDOW_EXCEEDED
    assert decision.delay is None
    assert decision.next_attempt_at is None


@pytest.mark.parametrize(
    ("classification", "expected_reason"),
    [
        (
            RetryClassification(
                RetryDisposition.FAIL_FAST,
                SystemErrorKind.AUTHENTICATION_FAILURE,
            ),
            RetryScheduleReason.OUTCOME_FAIL_FAST,
        ),
        (
            RetryClassification(
                RetryDisposition.NOT_RETRYABLE,
                TerminalOutcomeKind.VALID_ZERO_SCORE,
            ),
            RetryScheduleReason.OUTCOME_NOT_RETRYABLE,
        ),
    ],
)
def test_noneligible_classifications_never_schedule(
    classification: RetryClassification,
    expected_reason: RetryScheduleReason,
) -> None:
    decision = decide_retry_schedule(
        classification,
        retry_attempt_count=0,
        max_retries=3,
        cumulative_spend_usd=Decimal("0"),
        estimated_next_spend_usd=Decimal("0"),
        spend_ceiling_usd=Decimal("1"),
        base_delay=timedelta(seconds=10),
        max_delay=timedelta(minutes=5),
        jitter=timedelta(0),
        now=datetime(2026, 8, 31, 12, 0, tzinfo=UTC),
    )

    assert decision.reason is expected_reason
    assert decision.delay is None
    assert decision.next_attempt_at is None
    assert decision.outcome_reason is classification.reason


def test_retry_count_at_the_limit_is_refused() -> None:
    classification = RetryClassification(
        RetryDisposition.RETRY_ELIGIBLE,
        SystemErrorKind.TRANSIENT_PROVIDER_5XX,
    )

    decision = decide_retry_schedule(
        classification,
        retry_attempt_count=3,
        max_retries=3,
        cumulative_spend_usd=Decimal("0"),
        estimated_next_spend_usd=Decimal("0"),
        spend_ceiling_usd=Decimal("1"),
        base_delay=timedelta(seconds=10),
        max_delay=timedelta(minutes=5),
        jitter=timedelta(0),
        now=datetime(2026, 8, 31, 12, 0, tzinfo=UTC),
    )

    assert decision.reason is RetryScheduleReason.RETRY_COUNT_EXHAUSTED
    assert decision.delay is None
    assert decision.next_attempt_at is None


def test_projected_spend_above_the_hard_ceiling_is_refused() -> None:
    classification = RetryClassification(
        RetryDisposition.RETRY_ELIGIBLE,
        SystemErrorKind.SANDBOX_STARTUP_LOSS,
    )

    decision = decide_retry_schedule(
        classification,
        retry_attempt_count=0,
        max_retries=3,
        cumulative_spend_usd=Decimal("1.75"),
        estimated_next_spend_usd=Decimal("0.26"),
        spend_ceiling_usd=Decimal("2.00"),
        base_delay=timedelta(seconds=10),
        max_delay=timedelta(minutes=5),
        jitter=timedelta(0),
        now=datetime(2026, 8, 31, 12, 0, tzinfo=UTC),
    )

    assert decision.reason is RetryScheduleReason.SPEND_CEILING_EXCEEDED
    assert decision.delay is None
    assert decision.next_attempt_at is None


def test_no_spend_ceiling_means_no_spend_check() -> None:
    """An operator's retry carries no ceiling, so spend never refuses it here."""
    decision = decide_retry_schedule(
        RetryClassification(
            RetryDisposition.RETRY_ELIGIBLE,
            SystemErrorKind.SANDBOX_STARTUP_LOSS,
        ),
        retry_attempt_count=0,
        max_retries=3,
        cumulative_spend_usd=Decimal("1.75"),
        estimated_next_spend_usd=Decimal("1000"),
        spend_ceiling_usd=None,
        base_delay=timedelta(seconds=10),
        max_delay=timedelta(minutes=5),
        jitter=timedelta(0),
        now=datetime(2026, 8, 31, 12, 0, tzinfo=UTC),
    )

    assert decision.reason is RetryScheduleReason.SCHEDULED
    assert decision.next_attempt_at is not None


def test_spend_ceiling_comparison_preserves_exact_decimal_precision() -> None:
    decision = decide_retry_schedule(
        RetryClassification(
            RetryDisposition.RETRY_ELIGIBLE,
            SystemErrorKind.SANDBOX_STARTUP_LOSS,
        ),
        retry_attempt_count=0,
        max_retries=3,
        cumulative_spend_usd=Decimal("1"),
        estimated_next_spend_usd=Decimal("1e-28"),
        spend_ceiling_usd=Decimal("1"),
        base_delay=timedelta(seconds=10),
        max_delay=timedelta(minutes=5),
        jitter=timedelta(0),
        now=datetime(2026, 8, 31, 12, 0, tzinfo=UTC),
    )

    assert decision.reason is RetryScheduleReason.SPEND_CEILING_EXCEEDED
    assert decision.delay is None
    assert decision.next_attempt_at is None


def test_projected_spend_equal_to_the_hard_ceiling_can_schedule() -> None:
    classification = RetryClassification(
        RetryDisposition.RETRY_ELIGIBLE,
        SystemErrorKind.RATE_LIMIT,
    )

    decision = decide_retry_schedule(
        classification,
        retry_attempt_count=0,
        max_retries=1,
        cumulative_spend_usd=Decimal("1.75"),
        estimated_next_spend_usd=Decimal("0.25"),
        spend_ceiling_usd=Decimal("2.00"),
        base_delay=timedelta(seconds=10),
        max_delay=timedelta(minutes=5),
        jitter=timedelta(0),
        now=datetime(2026, 8, 31, 12, 0, tzinfo=UTC),
    )

    assert decision.reason is RetryScheduleReason.SCHEDULED


@pytest.mark.parametrize("invalid_count", [-1, True, 1.5])
def test_persisted_retry_count_must_be_an_exact_nonnegative_integer(
    invalid_count: object,
) -> None:
    classification = RetryClassification(
        RetryDisposition.RETRY_ELIGIBLE,
        SystemErrorKind.RATE_LIMIT,
    )

    with pytest.raises(ValueError, match="non-negative integer"):
        decide_retry_schedule(
            classification,
            retry_attempt_count=invalid_count,  # type: ignore[arg-type]
            max_retries=3,
            cumulative_spend_usd=Decimal("0"),
            estimated_next_spend_usd=Decimal("0"),
            spend_ceiling_usd=Decimal("1"),
            base_delay=timedelta(seconds=10),
            max_delay=timedelta(minutes=5),
            jitter=timedelta(0),
            now=datetime(2026, 8, 31, 12, 0, tzinfo=UTC),
        )


@pytest.mark.parametrize("invalid_limit", [-1, True, 1.5])
def test_max_retries_must_be_an_exact_nonnegative_integer(
    invalid_limit: object,
) -> None:
    classification = RetryClassification(
        RetryDisposition.RETRY_ELIGIBLE,
        SystemErrorKind.RATE_LIMIT,
    )

    with pytest.raises(ValueError, match="max_retries must be a non-negative integer"):
        decide_retry_schedule(
            classification,
            retry_attempt_count=0,
            max_retries=invalid_limit,  # type: ignore[arg-type]
            cumulative_spend_usd=Decimal("0"),
            estimated_next_spend_usd=Decimal("0"),
            spend_ceiling_usd=Decimal("1"),
            base_delay=timedelta(seconds=10),
            max_delay=timedelta(minutes=5),
            jitter=timedelta(0),
            now=datetime(2026, 8, 31, 12, 0, tzinfo=UTC),
        )


@pytest.mark.parametrize(
    ("field", "invalid", "error"),
    [
        ("cumulative_spend_usd", Decimal("-0.01"), ValueError),
        ("estimated_next_spend_usd", Decimal("NaN"), ValueError),
        ("spend_ceiling_usd", Decimal("Infinity"), ValueError),
        ("estimated_next_spend_usd", 0.25, TypeError),
    ],
)
def test_spend_budget_inputs_are_finite_nonnegative_decimals(
    field: str,
    invalid: object,
    error: type[Exception],
) -> None:
    classification = RetryClassification(
        RetryDisposition.RETRY_ELIGIBLE,
        SystemErrorKind.RATE_LIMIT,
    )
    arguments: dict[str, object] = {
        "retry_attempt_count": 0,
        "max_retries": 3,
        "cumulative_spend_usd": Decimal("0"),
        "estimated_next_spend_usd": Decimal("0.25"),
        "spend_ceiling_usd": Decimal("1"),
        "base_delay": timedelta(seconds=10),
        "max_delay": timedelta(minutes=5),
        "jitter": timedelta(0),
        "now": datetime(2026, 8, 31, 12, 0, tzinfo=UTC),
    }
    arguments[field] = invalid

    with pytest.raises(error, match="finite non-negative Decimal"):
        decide_retry_schedule(classification, **arguments)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("field", "invalid", "error", "message"),
    [
        ("base_delay", 10, TypeError, "base_delay must be a timedelta"),
        ("base_delay", timedelta(0), ValueError, "base_delay must be positive"),
        (
            "max_delay",
            timedelta(seconds=5),
            ValueError,
            "max_delay must be at least base_delay",
        ),
        (
            "jitter",
            timedelta(microseconds=-1),
            ValueError,
            "jitter must be non-negative",
        ),
        (
            "provider_retry_after",
            timedelta(seconds=-1),
            ValueError,
            "provider_retry_after must be non-negative",
        ),
        (
            "now",
            datetime(2026, 8, 31, 12, 0),
            ValueError,
            "now must be timezone-aware",
        ),
    ],
)
def test_retry_timing_inputs_fail_closed(
    field: str,
    invalid: object,
    error: type[Exception],
    message: str,
) -> None:
    classification = RetryClassification(
        RetryDisposition.RETRY_ELIGIBLE,
        SystemErrorKind.RATE_LIMIT,
    )
    arguments: dict[str, object] = {
        "retry_attempt_count": 0,
        "max_retries": 3,
        "cumulative_spend_usd": Decimal("0"),
        "estimated_next_spend_usd": Decimal("0.25"),
        "spend_ceiling_usd": Decimal("1"),
        "base_delay": timedelta(seconds=10),
        "max_delay": timedelta(minutes=5),
        "jitter": timedelta(0),
        "now": datetime(2026, 8, 31, 12, 0, tzinfo=UTC),
        "provider_retry_after": None,
    }
    arguments[field] = invalid

    with pytest.raises(error, match=message):
        decide_retry_schedule(classification, **arguments)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("classification", "error", "message"),
    [
        (
            RetryClassification(
                "retry_eligible",  # type: ignore[arg-type]
                SystemErrorKind.RATE_LIMIT,
            ),
            TypeError,
            "typed retry classification",
        ),
        (
            RetryClassification(
                RetryDisposition.RETRY_ELIGIBLE,
                TerminalOutcomeKind.MODEL_FAILURE,
            ),
            ValueError,
            "inconsistent retry classification",
        ),
        (
            RetryClassification(
                RetryDisposition.FAIL_FAST,
                SystemErrorKind.RATE_LIMIT,
            ),
            ValueError,
            "inconsistent retry classification",
        ),
    ],
)
def test_scheduler_requires_a_valid_merged_classification(
    classification: RetryClassification,
    error: type[Exception],
    message: str,
) -> None:
    with pytest.raises(error, match=message):
        decide_retry_schedule(
            classification,
            retry_attempt_count=0,
            max_retries=3,
            cumulative_spend_usd=Decimal("0"),
            estimated_next_spend_usd=Decimal("0"),
            spend_ceiling_usd=Decimal("1"),
            base_delay=timedelta(seconds=10),
            max_delay=timedelta(minutes=5),
            jitter=timedelta(0),
            now=datetime(2026, 8, 31, 12, 0, tzinfo=UTC),
        )


def test_capacity_unavailable_is_registered_for_agent_and_grader() -> None:
    """182: the single row backing both the agent and grader phases."""
    row = RETRY_POLICY_REGISTRY["capacity_unavailable"]

    assert row.kind is SystemErrorKind.CAPACITY_UNAVAILABLE
    assert row.stages == frozenset({"agent", "grader"})
    assert row.automatic is True


def test_a_provider_outage_in_the_agent_run_is_an_automatic_5xx_retry() -> None:
    """A provider 5xx that ends the agent's run retries like a gateway outage."""
    row = RETRY_POLICY_REGISTRY["provider_unavailable"]

    assert row.kind is SystemErrorKind.TRANSIENT_PROVIDER_5XX
    assert row.stages == frozenset({"agent"})
    assert row.automatic is True


def test_only_provider_outage_and_spot_preemption_retry_past_a_kept_trial() -> None:
    """A provider outage or a lost Spot VM can leave partial trial evidence."""
    assert {
        reason for reason, row in RETRY_POLICY_REGISTRY.items() if row.after_trial
    } == {"provider_unavailable", "spot_preempted"}
    row = RETRY_POLICY_REGISTRY["spot_preempted"]
    assert row.kind is SystemErrorKind.CAPACITY_UNAVAILABLE
    assert row.stages == frozenset({"agent", "grader"})
    assert row.automatic is True


def test_retry_policy_row_is_stage_scoped() -> None:
    """182: rate_limit is registered for the agent stage only."""
    assert retry_policy_row("rate_limit", "agent") is not None
    assert retry_policy_row("rate_limit", "grader") is None
    assert retry_policy_row("capacity_unavailable", "agent") is not None
    assert retry_policy_row("capacity_unavailable", "grader") is not None
    assert retry_policy_row("agent_execution", "agent") is None
    assert retry_policy_row(None, "agent") is None
    assert retry_policy_row("capacity_unavailable", None) is None


@pytest.mark.parametrize(
    ("reason", "stage", "runner_reported", "expected"),
    [
        # 182: the registry decides; the runner may only narrow it.
        ("capacity_unavailable", "agent", True, True),
        ("capacity_unavailable", "grader", True, True),
        ("capacity_unavailable", "agent", False, False),
        ("capacity_unavailable", "agent", None, False),
        ("rate_limit", "grader", True, False),
        ("agent_execution", "agent", True, False),
        (None, "agent", True, False),
    ],
)
def test_retryable_per_policy_narrows_never_widens(
    reason: str | None,
    stage: str | None,
    runner_reported: bool | None,
    expected: bool,
) -> None:
    assert retryable_per_policy(reason, stage, runner_reported) is expected


@pytest.mark.parametrize(
    "exception,retryable",
    [("TaskImageBuildSetupError", True), ("TaskImageBuildError", False)],
)
def test_source_build_grading_retry_distinguishes_setup_from_recipe(
    exception, retryable
):
    from ge_core.retry_policy import grading_failure_is_retryable

    assert grading_failure_is_retryable(exception, reward_error=False) is retryable


@pytest.mark.parametrize(
    "exception,retryable",
    [
        ("VerifierTimeoutError", False),
        ("AddTestsDirError", True),
        ("DownloadVerifierDirError", True),
        ("RewardFileNotFoundError", False),
        ("JudgeCliStaleError", False),
        (None, False),
    ],
)
def test_grading_retry_follows_harbor(exception, retryable) -> None:
    """A grading failure's retry flag is Harbor's row for its exception (1863)."""
    from ge_core.retry_policy import grading_failure_is_retryable

    assert grading_failure_is_retryable(exception, reward_error=False) is retryable
    assert grading_failure_is_retryable(exception, reward_error=True) is True


def test_a_studio_load_failure_is_a_retryable_agent_stage_reason() -> None:
    """423 Codex P1: red before -- the reason had no registry row, so a
    retryable Studio load failure offered no automatic or operator retry."""
    row = retry_policy_row("studio_load_failed", "agent")
    assert row is not None and row.automatic


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("gateway_transport", SystemErrorKind.TRANSIENT_PROVIDER_5XX),
        ("capacity_unavailable", SystemErrorKind.CAPACITY_UNAVAILABLE),
        ("authentication_failure", SystemErrorKind.AUTHENTICATION_FAILURE),
        ("model_failure", TerminalOutcomeKind.MODEL_FAILURE),
        ("runner_image_stale", None),
        (None, None),
    ],
)
def test_failure_kind_reads_a_registry_reason_or_a_kind_name(reason, expected):
    """One lookup from a failure reason to its kind, for payer and stats alike."""
    from ge_core.retry_policy import failure_kind

    assert failure_kind(reason) == expected
