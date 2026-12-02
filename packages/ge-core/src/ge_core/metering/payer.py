"""The versioned payer rule: which attempts the user or the platform pays for.

The user pays for compute used unless the platform caused it (2026-10-17 brainstorm).
A new failure kind fails the import-time check below until it has a row.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from ge_core.retry_policy import (
    RetryReason,
    SystemErrorKind,
    TerminalOutcomeKind,
    failure_kind,
)


class Payer(StrEnum):
    """Whose account an attempt's compute is charged to."""

    USER = "user"
    PLATFORM = "platform"


class AttemptOutcome(StrEnum):
    """How one metered attempt ended."""

    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    PREEMPTED = "preempted"
    NEVER_STARTED = "never_started"


#: Bumped whenever a row or reason set below changes; every close stores the version
#: it used.
PAYER_RULE_VERSION = "2026-12-02.1"


@dataclass(frozen=True, slots=True)
class PayerRow:
    """One failure reason and who pays when an attempt fails for it."""

    reason: RetryReason
    payer: Payer


#: Provider-side reasons (rate limit, 5xx, auth) are the user's own key's provider, so
#: the user pays; lane, capacity and platform faults are ours.
PAYER_ROWS: tuple[PayerRow, ...] = (
    PayerRow(SystemErrorKind.RATE_LIMIT, Payer.USER),
    PayerRow(SystemErrorKind.TRANSIENT_PROVIDER_5XX, Payer.USER),
    PayerRow(SystemErrorKind.SANDBOX_STARTUP_LOSS, Payer.PLATFORM),
    PayerRow(SystemErrorKind.WORKER_LEASE_LOSS, Payer.PLATFORM),
    PayerRow(SystemErrorKind.CAPACITY_UNAVAILABLE, Payer.PLATFORM),
    PayerRow(SystemErrorKind.PLATFORM_FAILURE, Payer.PLATFORM),
    PayerRow(SystemErrorKind.VOID_TRIAL, Payer.USER),
    PayerRow(SystemErrorKind.CANCELLED_TRIAL, Payer.USER),
    PayerRow(SystemErrorKind.AUTHENTICATION_FAILURE, Payer.USER),
    PayerRow(SystemErrorKind.CONFIGURATION_FAILURE, Payer.USER),
    PayerRow(SystemErrorKind.SCHEMA_FAILURE, Payer.USER),
    PayerRow(SystemErrorKind.TASK_CONTRACT_FAILURE, Payer.USER),
    PayerRow(TerminalOutcomeKind.MODEL_FAILURE, Payer.USER),
    PayerRow(TerminalOutcomeKind.VALID_ZERO_SCORE, Payer.USER),
    PayerRow(TerminalOutcomeKind.VERIFIER_REJECTION, Payer.USER),
    PayerRow(TerminalOutcomeKind.CANCELLED, Payer.USER),
    PayerRow(TerminalOutcomeKind.COMPLETED_UNSCORED, Payer.USER),
)

#: Outcomes whose payer does not depend on a failure reason.
OUTCOME_PAYERS: dict[AttemptOutcome, Payer] = {
    AttemptOutcome.COMPLETED: Payer.USER,
    AttemptOutcome.CANCELLED: Payer.USER,
    AttemptOutcome.PREEMPTED: Payer.PLATFORM,
    AttemptOutcome.NEVER_STARTED: Payer.PLATFORM,
}

#: Runner failure reasons outside the retry registry that only the platform causes:
#: a stale or missing runner build, a GPU-shape config gap, our own ingest failing.
#: `terminal_result_processing_failed` is set when the worker's ingest or cleanup
#: exhausts its retries; output that crashes ingest is an ingest bug, so we pay.
PLATFORM_FAILURE_REASONS = frozenset(
    {
        "runner_image_stale",
        "runner_code_unavailable",
        "gpu_shape_mismatch",
        "terminal_result_processing_failed",
        "runner_image_preparation_failed",
        # A Harbor run job that ended with no trial at all (service.py); an agent crash
        # still leaves a trial, recorded as agent_environment_error, the user's to pay.
        "run_result_missing",
    }
)

#: Reasons the user pays for whatever their kind, since the run's own work can cause
#: them: an agent that fills /app also fails `artifact_collection_failed` (STA-170).
USER_PAID_REASONS = frozenset({"artifact_collection_failed"})

_BY_REASON = {row.reason: row.payer for row in PAYER_ROWS}


def _check_complete() -> None:
    """Refuse to import while a failure reason or outcome has no payer row."""
    reasons = {*SystemErrorKind, *TerminalOutcomeKind}
    missing = sorted(str(reason) for reason in reasons - _BY_REASON.keys())
    if missing or len(_BY_REASON) != len(PAYER_ROWS):
        raise RuntimeError(f"payer rule rows missing or repeated: {missing}")
    unruled = set(AttemptOutcome) - OUTCOME_PAYERS.keys() - {AttemptOutcome.FAILED}
    if unruled:
        raise RuntimeError(f"attempt outcomes with no payer: {sorted(unruled)}")


_check_complete()


def payer_for(outcome: AttemptOutcome, failure_reason: str | None = None) -> Payer:
    """Who pays for an attempt; a failure reads its reason via the retry registry."""
    if outcome is not AttemptOutcome.FAILED:
        return OUTCOME_PAYERS[outcome]
    if failure_reason in PLATFORM_FAILURE_REASONS:
        return Payer.PLATFORM
    if failure_reason in USER_PAID_REASONS:
        return Payer.USER
    kind = failure_kind(failure_reason)
    # Not shown to be the platform's: the user pays, per the payer rule.
    return _BY_REASON[kind] if kind is not None else Payer.USER


def failure_class(failure_reason: str | None) -> Literal["system", "agent"]:
    """`system` when a system kind or platform reason explains the failure, else
    `agent`; evaluation statistics leave system failures out of a model's rates."""
    if failure_reason in PLATFORM_FAILURE_REASONS:
        return "system"
    return (
        "system"
        if isinstance(failure_kind(failure_reason), SystemErrorKind)
        else "agent"
    )
