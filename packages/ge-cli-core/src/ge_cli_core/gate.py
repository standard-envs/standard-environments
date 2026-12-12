"""The validity gate's rungs, errors and outcomes, and the functions that read a
stored gate row, shared by the CLI's local gate and the server."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

# Review finding shown invalid: the original move kept the docstrings and comments
# verbatim to avoid mixing wording edits into the move.


class GateRung(StrEnum):
    """Validity gate rungs: run nop first and oracle only after nop passes."""

    NOP = "nop"
    ORACLE = "oracle"


class GateCredentialPolicy(StrEnum):
    """Which credential provenance a requested gate run may use."""

    AUTO = "auto"
    OWNER_KEYS_REQUIRED = "owner_keys_required"

    @classmethod
    def _missing_(cls, value: object) -> GateCredentialPolicy | None:
        """Accept `platform_required`, the old spelling, while older clients send it.

        The OpenAPI enum lists only `owner_keys_required`."""
        return cls.OWNER_KEYS_REQUIRED if value == "platform_required" else None


#: What each rung must score for the task to be well-formed. A task where a
#: do-nothing agent scores above zero is rewarding something other than the
#: work; one where the reference solution scores below one has a rubric nobody
#: can satisfy.
#:
#: Here rather than beside either caller, because both the CLI's local gate and
#: the server's ladder compare against it *and* decide whether to climb on it.
#: Two copies is two thresholds, and the day one moves a task passes on a laptop
#: and fails on the server with no way to say which verdict was real -- the same
#: reasoning as `harbor.scoring.main_score`. `GateRung` is a `StrEnum` and hashes
#: as its value, so a caller holding Harbor's bare agent name can index this
#: without converting.
RUNG_TARGETS: dict[GateRung, float] = {GateRung.NOP: 0.0, GateRung.ORACLE: 1.0}


class GateError(StrEnum):
    """Classify why a gate produced no result for reporting and metrics."""

    #: Harbor's `RewardFileNotFoundError`: the trial ran and wrote no reward
    #: file. This is a void.
    REWARD_FILE_MISSING = "reward_file_missing"
    #: The agent or verifier image could not be resolved or pulled.
    IMAGE_UNRESOLVABLE = "image_unresolvable"
    #: The verifier itself crashed rather than scoring low.
    VERIFIER_FAILED = "verifier_failed"
    #: An expected artifact handoff between agent and verifier was absent
    #: in the `environment_mode = "separate"` path.
    ARTIFACT_MISSING = "artifact_missing"
    #: A judge API error -- auth, rate limit, overload -- voided the whole
    #: trial, taking the programmatic dimensions with it.
    JUDGE_UNAVAILABLE = "judge_unavailable"
    #: The trial exceeded its wall clock.
    TIMEOUT = "timeout"
    #: The container died mid-trial.
    CONTAINER_CRASHED = "container_crashed"
    #: Credentials failed at run time.
    CREDENTIALS_FAILED = "credentials_failed"
    #: Anything else the runner could not classify. Deliberately last: a code
    #: that means "unclassified" is honest, and forcing an unknown failure into
    #: a specific bucket makes the taxonomy lie.
    HARNESS_ERROR = "harness_error"


class GateOutcome(StrEnum):
    """Name the gate outcomes shared by the CLI, API and web client."""

    #: Positive evidence that the gate could not answer: an exception count
    #: above zero, or a harness-level failure that produced no trial at all.
    VOID = "void"
    #: The gate has never executed against this bundle.
    NOT_RUN = "not_run"
    #: A do-nothing agent scored above zero -- the task measures nothing.
    NOP_POSITIVE = "nop_positive"
    #: The reference solution does not satisfy the criteria.
    ORACLE_BELOW_ONE = "oracle_below_one"
    #: Both rungs are clean but one of canary / schema / quality is not.
    CHECKS_FAILED = "checks_failed"
    #: All five checks hold and nothing voided. Mirrors `passed` exactly.
    PASSING = "passing"


#: Outcome precedence: a void outranks absence of evidence and stale rewards.
GATE_OUTCOME_PRECEDENCE: tuple[GateOutcome, ...] = (
    GateOutcome.VOID,
    GateOutcome.NOT_RUN,
    GateOutcome.NOP_POSITIVE,
    GateOutcome.ORACLE_BELOW_ONE,
    GateOutcome.CHECKS_FAILED,
    GateOutcome.PASSING,
)


def gate_exceptions_clear(
    nop_exceptions: int | None, oracle_exceptions: int | None
) -> bool:
    """Whether neither rung recorded an exception.

    `None` counts as zero, mirroring the database's
    `COALESCE(nop_exceptions, 0) = 0` exactly. NULL means "the runner has not
    said", and a gate that has not run fails on `nop_reward` already -- making
    it fail twice would not make it more failed, and the two spellings must
    agree or `passed` means one thing in Postgres and another in Python.
    """
    return (nop_exceptions or 0) == 0 and (oracle_exceptions or 0) == 0


def gate_passed(
    *,
    nop_reward: float | None,
    oracle_reward: float | None,
    nop_exceptions: int | None,
    oracle_exceptions: int | None,
    gate_error: GateError | None,
    canary_present: bool,
    schema_valid: bool,
    quality_check_passed: bool,
) -> bool:
    """The five checks, plus the two conditions that make an answer possible.

    Conjunct-for-conjunct the generated `passed` column on
    `validity_gate_results`. A divergence here means the answer depends on who
    is asked, and `alembic check` cannot catch it -- it warns "Computed default
    ... cannot be modified" and moves on.
    """
    return (
        gate_error is None
        and gate_exceptions_clear(nop_exceptions, oracle_exceptions)
        and nop_reward == 0.0
        and oracle_reward == 1.0
        # canary is provenance, not a check (ruling 2026-08-27) -- counting
        # it made PASSING unreachable for the whole imported corpus.
        and schema_valid
        and quality_check_passed
    )


def gate_outcome(
    *,
    checked_at: datetime | None,
    nop_reward: float | None,
    oracle_reward: float | None,
    nop_exceptions: int | None,
    oracle_exceptions: int | None,
    gate_error: GateError | None,
    canary_present: bool,
    schema_valid: bool,
    quality_check_passed: bool,
) -> GateOutcome:
    """Map a stored gate row to the shared outcome in precedence order.
    Passing uses the same checks as `gate_passed`."""
    if gate_error is not None or not gate_exceptions_clear(
        nop_exceptions, oracle_exceptions
    ):
        return GateOutcome.VOID
    if checked_at is None:
        return GateOutcome.NOT_RUN
    if nop_reward != 0.0:
        return GateOutcome.NOP_POSITIVE
    if oracle_reward != 1.0:
        return GateOutcome.ORACLE_BELOW_ONE
    # canary excluded from checks per the same ruling as gate_passed.
    if not (schema_valid and quality_check_passed):
        return GateOutcome.CHECKS_FAILED
    return GateOutcome.PASSING
