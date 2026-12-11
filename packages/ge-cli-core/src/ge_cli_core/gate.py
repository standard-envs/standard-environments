"""The validity gate's rungs, errors and outcomes, and the functions that read a
stored gate row, shared by the CLI's local gate and the server."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

# Review finding shown invalid: the long docstrings and comments below moved verbatim
# from ge_core/models/task.py (STA-793; `git diff --color-moved` shows them as moved),
# and trimming them during the move would mix an edit into it.


class GateRung(StrEnum):
    """The two rungs of the validity gate, in the order they must run.

    A ladder, not a pair. The rungs are not equivalent and the difference is
    the whole reason the order matters:

    * **nop is free.** A do-nothing agent writes no answer, so a well-authored
      `tests/test.sh` short-circuits to a zero reward without ever calling a
      judge. It can be run across an entire corpus for nothing.
    * **oracle costs money.** `solution/solve.sh` writes the gold answer, so the
      verifier grades for real and any task with a rubric invokes a judge.

    The gate exists to establish that a task is *in order* before a real agent
    is pointed at it (SPEC 3.4), and oracle **is** a real agent. A task where
    doing nothing already scores is measuring something other than the work, so
    running the reference solution against it answers no question -- it just
    spends money confirming a task we have already disqualified. So a failed nop
    ends the ladder, and `oracle` is only ever queued behind a clean `nop`.
    """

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
    """Why the validity gate produced no trial result at all.

    A taxonomy rather than free text because "how many tasks voided, and on
    what" is a question the authoring loop has to answer continuously (SPEC
    8.4b-i layer 2, 8.4d harness attribution). Free text answers it with a
    `LIKE '%image%'` that is wrong the first time someone rewords a message,
    and a void that cannot be counted cannot be excluded from metrics -- which
    is exactly what SPEC 8.4d requires of a harness-attributable failure.

    Every member below is a failure mode the spec already observed or named;
    none is invented. The catch-all exists so an unrecognised failure is
    recorded honestly rather than forced into the nearest wrong bucket, and
    `gate_error_detail` carries the message the code cannot.
    """

    #: Harbor's `RewardFileNotFoundError`: the trial ran and wrote no reward
    #: file. The canonical void, verified in the spike (SPEC 5.3a).
    REWARD_FILE_MISSING = "reward_file_missing"
    #: The agent or verifier image could not be resolved or pulled (SPEC 8.4b).
    IMAGE_UNRESOLVABLE = "image_unresolvable"
    #: The verifier itself crashed rather than scoring low (SPEC 8.4b).
    VERIFIER_FAILED = "verifier_failed"
    #: An expected artifact handoff between agent and verifier was absent
    #: (SPEC 8.4b, the `environment_mode = "separate"` path).
    ARTIFACT_MISSING = "artifact_missing"
    #: A judge API error -- auth, rate limit, overload -- voided the whole
    #: trial, taking the programmatic dimensions with it (SPEC 5.3a).
    JUDGE_UNAVAILABLE = "judge_unavailable"
    #: The trial exceeded its wall clock (SPEC 8.4d, harness-attributable).
    TIMEOUT = "timeout"
    #: The container died mid-trial (SPEC 8.4d, harness-attributable).
    CONTAINER_CRASHED = "container_crashed"
    #: Credentials failed at run time (SPEC 8.4d, harness-attributable).
    CREDENTIALS_FAILED = "credentials_failed"
    #: Anything else the runner could not classify. Deliberately last: a code
    #: that means "unclassified" is honest, and forcing an unknown failure into
    #: a specific bucket makes the taxonomy lie.
    HARNESS_ERROR = "harness_error"


class GateOutcome(StrEnum):
    """What a recorded gate row *means*, named once for every caller.

    SPEC 8.4b gives four meanings and R9 insists they stay distinct; a fifth,
    `NOT_RUN`, is the state every row is in before the gate has ever executed,
    and a sixth, `CHECKS_FAILED`, is the remainder (see `gate_outcome`).

    The API, the CLI, and the web client all need this vocabulary. Deriving it
    three times is how three surfaces end up disagreeing about whether a void
    trial is a zero -- which is the confusion this whole ticket exists to end.
    """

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


#: The order `gate_outcome` tests its branches. The ordering *is* the product
#: decision, so it is written down once here rather than implied by the shape of
#: an if-chain.
#:
#: `VOID` outranks everything, including `NOT_RUN`. A recorded exception is
#: positive evidence that a trial happened and produced nothing; a NULL
#: `checked_at` is only the absence of evidence, and absence must not outrank
#: presence. It also outranks the two reward outcomes because a void trial wrote
#: no reward file, so any reward value sitting beside it is stale or meaningless
#: and must never be the headline (SPEC 5.3a, R9).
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
    ... cannot be modified" and moves on. `test_generated_passed_matches_ge_core`
    is what actually holds the two together.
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
    """Map a stored gate row to its SPEC 8.4b meaning.

    One function, so the API, the CLI, and the web client cannot each invent a
    slightly different reading of the same row. Precedence is
    `GATE_OUTCOME_PRECEDENCE` and the reasoning lives there.

    `PASSING` mirrors `gate_passed` rather than a friendlier four-check
    variant. `quality_check_passed` is false on every row today, so `PASSING` is
    currently unreachable -- that is a real gap in the pipeline, not something
    to paper over by giving the read model a lower bar than the database.
    """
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
