"""The validity gate, run from a contributor's laptop (SPEC 3.4, 8.4b).

The same gate ticket 010 runs server-side, against a directory instead of a
stored bundle. Everything that *decides* anything is imported from `ge-core` --
`main_score`, `classify_exception`, `gate_passed`, `gate_outcome` -- so the two
cannot drift: a task that passes here passes there, and a void is a void in both
places. What lives here is only the part the server does not have, which is
running `harbor` against a working tree and reading the files it leaves behind.

**A ladder, not a pair** (010). nop runs first and free; oracle is queued behind
it only when nop came back clean and zero. A task where doing nothing already
scores is measuring something other than the work, and grading the reference
solution against it answers no question -- it just spends money confirming a task
we have already ruled out. Locally that money is a judge call, and locally the
person paying is the contributor.

**Void is not zero.** A rung that threw, or produced no trustworthy complete
reward, records an exception and leaves its reward NULL. Writing 0.0 would make
"the task is broken" indistinguishable from "a do-nothing agent legitimately
scored nothing", which is the confusion SPEC 8.4b and R9 exist to end -- and
which the previous rendering here produced, reporting a void as
`run failed: ...` under a red FAIL mark that reads as a score of zero.
"""

from __future__ import annotations

import json
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from ge_cli import _harbor
from ge_cli._harbor import InvalidRewardFile
from ge_core.harbor.errors import classify_exception
from ge_core.harbor.reward_errors import reward_error_category
from ge_core.harbor.safe_read import ConfinedReadRefusedError, read_confined_text
from ge_core.harbor.scoring import NoMainScore, main_score
from ge_core.models.task import (
    RUNG_TARGETS,
    GateError,
    GateOutcome,
    GateRung,
    gate_outcome,
    gate_passed,
)

#: What each outcome *means*, in the words SPEC 8.4b uses. The point of the
#: four is that each names the defect rather than showing a red mark: "FAIL"
#: beside a number tells an author nothing about which of three unrelated
#: things went wrong.
OUTCOME_MEANING: dict[GateOutcome, str] = {
    GateOutcome.NOP_POSITIVE: (
        "criteria pass without any work -- the task is not measuring anything"
    ),
    GateOutcome.ORACLE_BELOW_ONE: (
        "the reference solution does not satisfy the criteria"
    ),
    GateOutcome.VOID: (
        "**void, not failed** -- no trustworthy complete reward was produced"
    ),
    GateOutcome.PASSING: "gradeable; quality checks are separate",
    GateOutcome.CHECKS_FAILED: (
        "both rungs are clean; a structural or quality check is not"
    ),
    GateOutcome.NOT_RUN: "the rungs did not run, so the gate has no verdict",
}


@dataclass(slots=True)
class RungResult:
    """One rung of the ladder, read off what `harbor run` left on disk.

    Mirrors `ge_api.services.gate.RungResult` field for field, because the two
    feed the same `gate_outcome` call and a rung that means different things on
    the two sides of the seam is the bug this ticket exists to prevent.
    """

    rung: GateRung
    reward: float | None = None
    #: `None` means the rung never ran (`--skip-run`, or the ladder stopped
    #: below it). `0` means it ran and threw nothing. Those are different facts
    #: and 009's read model reads them differently.
    exceptions: int | None = None
    error: GateError | None = None
    detail: str | None = None

    @property
    def ran(self) -> bool:
        return self.exceptions is not None

    @property
    def answered(self) -> bool:
        """Whether the rung produced a number the gate can judge."""
        return self.exceptions == 0 and self.reward is not None

    @property
    def clean(self) -> bool:
        """Whether the rung answered *and* answered what it had to."""
        return self.answered and self.reward == RUNG_TARGETS[self.rung]


@dataclass(frozen=True, slots=True)
class TrialException:
    """Harbor's exception type, kept separate from its human detail."""

    exception_type: str
    detail: str


@dataclass(slots=True)
class LocalGate:
    """Every input `gate_outcome` needs, gathered locally.

    Deliberately not a `ValidityGateResult`: that model is keyed by `task_id`
    and `digest`, which a working tree does not have until it is ingested. The
    verdict is computed by calling the model's own module-level functions, so
    the arithmetic is shared even though the row is not.
    """

    nop: RungResult = field(
        default_factory=lambda: RungResult(rung=GateRung.NOP),
    )
    oracle: RungResult = field(
        default_factory=lambda: RungResult(rung=GateRung.ORACLE),
    )
    canary_present: bool = False
    schema_valid: bool = False
    quality_check_passed: bool = False
    quality_check_notes: str | None = None
    checked_at: datetime | None = None
    #: Which checks the operator opted out of. Tracked because a check that was
    #: skipped is not a check that failed -- see `satisfied`.
    skipped: frozenset[str] = frozenset()

    @property
    def gate_error(self) -> GateError | None:
        """The first rung that ran and could not answer, in SPEC 3.4's order."""
        for rung in (self.nop, self.oracle):
            if rung.ran and not rung.answered:
                return rung.error or GateError.HARNESS_ERROR
        return None

    @property
    def gate_error_detail(self) -> str | None:
        for rung in (self.nop, self.oracle):
            if rung.ran and not rung.answered:
                return rung.detail
        return None

    def _inputs(self) -> dict[str, object]:
        return {
            "nop_reward": self.nop.reward,
            "oracle_reward": self.oracle.reward,
            "nop_exceptions": self.nop.exceptions,
            "oracle_exceptions": self.oracle.exceptions,
            "gate_error": self.gate_error,
            "canary_present": self.canary_present,
            "schema_valid": self.schema_valid,
            "quality_check_passed": self.quality_check_passed,
        }

    @property
    def outcome(self) -> GateOutcome:
        return gate_outcome(checked_at=self.checked_at, **self._inputs())  # type: ignore[arg-type]

    @property
    def passed(self) -> bool:
        return gate_passed(**self._inputs())  # type: ignore[arg-type]

    @property
    def satisfied(self) -> bool:
        """Whether every check that actually ran came back clean.

        Not the same question as `passed`, and the difference is the exit code.
        `passed` is the database's five-of-five verdict and it is what goes in
        the JSON, unchanged, so CI and the server read one number. This is what
        `se task validate` exits on, and it differs in exactly one way: **a
        check the operator skipped is not a check that failed.**
        `--skip-quality` exists so a contributor can iterate without paying for
        tokens, and `--skip-run` so they can check structure without waiting on
        Docker; making either exit 1 would make both useless.
        """
        if "runs" not in self.skipped and not (self.nop.clean and self.oracle.clean):
            return False
        if "quality" not in self.skipped and not self.quality_check_passed:
            return False
        return self.canary_present and self.schema_valid

    @property
    def meaning(self) -> str:
        """What the outcome means, in the words SPEC 8.4b uses.

        `CHECKS_FAILED` is the one that needs a caveat rather than a sentence.
        Reaching it because a check *failed* and reaching it because the
        operator *skipped* one are different situations with the same code, and
        the read model has no sixth value for the second -- deliberately, since
        the database has no way to store "not asked" either. So the code stays
        009's and the sentence says which it was.
        """
        failed_checks: list[str] = []
        if not self.canary_present:
            failed_checks.append("instruction canary is missing")
        if not self.schema_valid:
            failed_checks.append("structural or profile validation failed")
        if "quality" not in self.skipped and not self.quality_check_passed:
            failed_checks.append("quality check failed")

        if (
            self.skipped
            and failed_checks
            and self.outcome
            in {
                GateOutcome.CHECKS_FAILED,
                GateOutcome.NOT_RUN,
            }
        ):
            return "executed checks failed: " + "; ".join(failed_checks)
        if self.outcome is GateOutcome.CHECKS_FAILED and self.skipped:
            return (
                "both rungs are clean; "
                f"{', '.join(sorted(self.skipped))} was skipped, and a skipped "
                "check is not a passed one"
            )
        return OUTCOME_MEANING[self.outcome]

    def document(self) -> dict[str, object]:
        """The JSON `--json` prints: 009's read model, field for field.

        `exceptions` is the rollup the acceptance names -- the total across both
        rungs -- and sits beside the per-rung counts rather than replacing them,
        because "which rung voided" is the question an author actually has.
        """
        return {
            "outcome": self.outcome.value,
            "passed": self.passed,
            "nop_reward": self.nop.reward,
            "oracle_reward": self.oracle.reward,
            "exceptions": (self.nop.exceptions or 0) + (self.oracle.exceptions or 0),
            "nop_exceptions": self.nop.exceptions,
            "oracle_exceptions": self.oracle.exceptions,
            "gate_error": self.gate_error.value if self.gate_error else None,
            "gate_error_detail": self.gate_error_detail,
            "canary_present": self.canary_present,
            "schema_valid": self.schema_valid,
            "quality_check_passed": self.quality_check_passed,
            "quality_check_notes": self.quality_check_notes,
            "checked_at": self.checked_at.isoformat() if self.checked_at else None,
            "meaning": self.meaning,
            "skipped": sorted(self.skipped),
            "satisfied": self.satisfied,
        }


def run_ladder(
    task_dir: Path,
    *,
    judge: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    judge_env_file: Path | None = None,
) -> tuple[RungResult, RungResult, datetime]:
    """Run nop, then oracle only if nop earned it. Returns both and the time.

    The climb condition is `ge_api.services.gate._should_climb`'s, written over
    the same `RUNG_TARGETS` from `ge-core` rather than a local literal --
    `ge-cli` cannot import `ge_api`, so single-sourcing the threshold is the
    only thing that keeps a laptop and the server from disagreeing about
    whether a nop was clean enough to spend money on.
    """
    nop = run_rung(
        task_dir,
        GateRung.NOP,
        judge=judge,
        model=model,
        effort=effort,
        judge_env_file=judge_env_file,
    )
    oracle = RungResult(rung=GateRung.ORACLE)
    if nop.clean:
        oracle = run_rung(
            task_dir,
            GateRung.ORACLE,
            judge=judge,
            model=model,
            effort=effort,
            judge_env_file=judge_env_file,
        )
    return nop, oracle, datetime.now(UTC)


def run_rung(
    task_dir: Path,
    rung: GateRung,
    *,
    judge: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    judge_env_file: Path | None = None,
) -> RungResult:
    """Run one trial with *rung*'s agent in a throwaway jobs dir and read it back.

    A rung that throws, omits ``reward.json``, produces an untrustworthy reward
    map, or has no unambiguous aggregate produced no trustworthy complete
    reward. It is void rather than scored zero (SPEC 5.3a, R9). The last case
    is an authoring defect rather than a harness one, and ``main_score`` raising
    is how it announces itself; folding it into "the task scored badly" is
    exactly the guess ``NoMainScore`` exists to refuse.
    """
    with tempfile.TemporaryDirectory(prefix=f"ge-gate-{rung.value}-") as tmp:
        jobs_dir = Path(tmp)
        result = _harbor.secure_gate_run(
            task_dir=task_dir,
            rung=rung,
            jobs_dir=jobs_dir,
            judge=judge,
            model=model,
            effort=effort,
            judge_env_file=judge_env_file,
        )

        jobs_root = jobs_dir.resolve()
        trial_dir = _harbor.resolve_trial_dir(jobs_root)
        thrown = _trial_exception(trial_dir, root=jobs_root)
        if thrown is not None:
            return RungResult(
                rung=rung,
                exceptions=1,
                error=classify_exception(thrown.exception_type),
                detail=thrown.detail,
            )

        dimension_errors = _harbor.read_reward_errors(jobs_dir, trial_dir=trial_dir)
        try:
            rewards = _harbor.read_reward(jobs_dir, trial_dir=trial_dir)
        except FileNotFoundError:
            if dimension_errors:
                rewards = {}
            else:
                return RungResult(
                    rung=rung,
                    exceptions=1,
                    error=GateError.REWARD_FILE_MISSING,
                    detail=_tail(result.stderr, result.stdout),
                )
        except _harbor.EmptyRewardFile as exc:
            if dimension_errors:
                rewards = {}
            else:
                return RungResult(
                    rung=rung,
                    exceptions=1,
                    error=GateError.VERIFIER_FAILED,
                    detail=str(exc),
                )
        except InvalidRewardFile as exc:
            return RungResult(
                rung=rung,
                exceptions=1,
                error=GateError.VERIFIER_FAILED,
                detail=str(exc),
            )

        if dimension_errors:
            ordered = sorted(dimension_errors.items())
            verifier_errors = [
                item
                for item in ordered
                if reward_error_category(item[0], item[1].get("kind")) == "verifier"
            ]
            judge_errors = [
                item
                for item in ordered
                if reward_error_category(item[0], item[1].get("kind")) == "judge"
            ]
            aggregate_errors = [
                item
                for item in ordered
                if reward_error_category(item[0], item[1].get("kind")) == "aggregate"
            ]
            if verifier_errors:
                error = GateError.VERIFIER_FAILED
                candidates = verifier_errors
            elif judge_errors:
                error = GateError.JUDGE_UNAVAILABLE
                candidates = [*aggregate_errors, *judge_errors]
            else:
                error = GateError.VERIFIER_FAILED
                candidates = aggregate_errors
            dimension, outcome = next(
                (item for item in candidates if item[0] == "reward"), candidates[0]
            )
            attempts = outcome.get("attempts")
            attempted = f" after {attempts} attempt(s)" if attempts is not None else ""
            return RungResult(
                rung=rung,
                exceptions=1,
                error=error,
                detail=(
                    f"dimension {dimension!r} errored{attempted}: {outcome['error']}"
                ),
            )

        try:
            return RungResult(rung=rung, reward=main_score(rewards), exceptions=0)
        except NoMainScore as exc:
            return RungResult(
                rung=rung,
                exceptions=1,
                error=GateError.VERIFIER_FAILED,
                detail=str(exc),
            )


def _trial_exception(
    trial_dir: Path, *, root: Path | None = None
) -> TrialException | None:
    """The exception type Harbor recorded on the trial, if it recorded one.

    Harbor writes one `result.json` per trial directory with an
    `exception_info` object; the same field `services/api` reads back off the
    ingested row. Reading it is what lets a local gate say *which* failure
    voided the rung -- image, timeout, judge, verifier -- instead of reporting
    every one of them as a missing reward file.
    """
    path = trial_dir / "result.json"
    read_root = (
        root if root is not None and trial_dir.is_relative_to(root) else trial_dir
    )
    try:
        payload = json.loads(read_confined_text(path, root=read_root, encoding="utf-8"))
    except ConfinedReadRefusedError as exc:
        return TrialException(
            exception_type="InvalidResultFile",
            detail=f"refused non-regular result.json: {exc}",
        )
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    info = payload.get("exception_info") or {}
    thrown = isinstance(info, dict) and info.get("exception_type")
    if thrown:
        raw_message = info.get("exception_message")
        message = str(raw_message).strip().splitlines() if raw_message else []
        detail = f"{thrown}: {message[0]}" if message else str(thrown)
        return TrialException(exception_type=str(thrown), detail=detail)
    return None


def _tail(*streams: str | None, lines: int = 5) -> str:
    """The last few lines of whichever stream carried the failure."""
    for stream in streams:
        text = (stream or "").strip()
        if text:
            return " / ".join(text.splitlines()[-lines:])[:2000]
    return "harbor produced no output"
