"""Each agent's own score in a team's reward map, for a grader that declares it."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import unquote_to_bytes

#: The key a grader sets to 1 beside its scores; a slash alone declares nothing.
SEAT_SCORES_V1 = "seat_scores_v1"
SCORE_PREFIX = "seat_scores/"
NOT_USED_PREFIX = "seat_not_used/"
_ENCODED = re.compile(r"(?:[A-Za-z0-9._~-]|%[0-9A-Fa-f]{2})+")


@dataclass(frozen=True, slots=True)
class SeatGrade:
    """One seat's score, or None where the grader marked the seat not used."""

    seat_name: str
    score: float | None


@dataclass(frozen=True, slots=True)
class SeatScores:
    """What one grade's declaration holds; *detail* never quotes the grader."""

    status: Literal["ok", "unavailable", "malformed"]
    detail: str | None = None
    grades: tuple[SeatGrade, ...] = ()
    version: str = SEAT_SCORES_V1


class _MalformedSeatScores(ValueError):
    """A declared map that breaks the contract."""


def team_rewards(rewards: Mapping[str, Any]) -> Mapping[str, Any]:
    """The team's own dimensions: *rewards* without what a declared contract holds."""
    if SEAT_SCORES_V1 not in rewards:
        return rewards
    return {
        name: value
        for name, value in rewards.items()
        if name != SEAT_SCORES_V1
        and not str(name).startswith((SCORE_PREFIX, NOT_USED_PREFIX))
    }


def _number(value: object) -> float:
    """A finite number; Harbor has already turned a JSON true into 1.0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _MalformedSeatScores("a seat value is not a number")
    try:
        number = float(value)
    except OverflowError:
        number = math.inf
    if not math.isfinite(number):
        raise _MalformedSeatScores("a seat value is not finite")
    return number


def _seat_name(encoded: str) -> str:
    """The seat that a percent-encoded name stands for."""
    if _ENCODED.fullmatch(encoded) is None:
        raise _MalformedSeatScores("a seat name is not percent-encoded")
    try:
        return unquote_to_bytes(encoded).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _MalformedSeatScores("a seat name is not UTF-8") from exc


def _seat_keys(
    rewards: Mapping[str, Any],
    roster: Collection[str],
    stored_name: Callable[[str], str],
) -> dict[str, str]:
    """The one key that a declared map has for each seat it names."""
    if _number(rewards.get(SEAT_SCORES_V1)) != 1:
        raise _MalformedSeatScores(f"{SEAT_SCORES_V1} is not 1")
    keys: dict[str, str] = {}
    for key, value in rewards.items():
        prefix = next(
            (p for p in (SCORE_PREFIX, NOT_USED_PREFIX) if key.startswith(p)), ""
        )
        if not prefix:
            continue
        seat = stored_name(_seat_name(key.removeprefix(prefix)))
        if seat not in roster:
            raise _MalformedSeatScores("a seat name is not in the team")
        if seat in keys:
            raise _MalformedSeatScores("a seat is named twice")
        if _number(value) != 1 and prefix == NOT_USED_PREFIX:
            raise _MalformedSeatScores("a not-used marker is not 1")
        keys[seat] = key
    return keys


def _rewards(record: object) -> Mapping[str, Any]:
    """A trial's or step's reward map, empty without one."""
    verifier = record.get("verifier_result") if isinstance(record, Mapping) else None
    rewards = verifier.get("rewards") if isinstance(verifier, Mapping) else None
    return rewards if isinstance(rewards, Mapping) else {}


def _may_be_mean(root: Mapping[str, Any], steps: Sequence[Mapping[str, Any]]) -> bool:
    """Whether *root* is what Harbor's mean of *steps* gives, a copy of the last or not.
    No trial record says which one Harbor took."""
    try:
        return all(
            sum(step.get(key, 0) for step in steps) / len(steps) == root.get(key)
            for key in set().union(*steps)
        )
    except (OverflowError, TypeError):
        return False


def parse_seat_scores(
    trial_result: Mapping[str, Any],
    roster: Collection[str],
    stored_name: Callable[[str], str] = str,
) -> SeatScores | None:
    """The seats that a trial's grade scores or marks not used, None undeclared. A seat
    left out has no grade. *stored_name* gives a seat's name as the *roster* has it."""
    root = _rewards(trial_result)
    steps = [_rewards(step) for step in trial_result.get("step_results") or ()]
    if not any(SEAT_SCORES_V1 in rewards for rewards in (root, *steps)):
        return None
    if SEAT_SCORES_V1 not in root:
        return SeatScores(
            "unavailable", "the trial's own rewards declare no seat scores"
        )
    if not roster:
        return SeatScores("unavailable", "the team's seats are not known")
    # Harbor copies the last step's map (`final`) or takes each key's mean with a
    # missing key as 0, so the mean of a seat that some step left out is no score.
    copied = not steps or (root == steps[-1] and not _may_be_mean(root, steps))
    if not copied and any(SEAT_SCORES_V1 not in rewards for rewards in steps):
        return SeatScores("unavailable", "a step declares no seat scores")
    try:
        named = [
            _seat_keys(m, roster, stored_name) for m in ([root] if copied else steps)
        ]
        # Review finding (this never runs) shown invalid: Harbor divides by the task's
        # configured steps, so one that never ran, which no record here shows, leaves
        # the mean below 1 though each recorded step says 1.
        if not copied and _number(root[SEAT_SCORES_V1]) != 1:
            return SeatScores("unavailable", "a step that never ran has no seat scores")
        alike = set.intersection(*(set(keys.items()) for keys in named))
        grades = tuple(
            SeatGrade(
                seat,
                None if key.startswith(NOT_USED_PREFIX) else _number(root.get(key)),
            )
            for seat, key in sorted(alike)
        )
    except _MalformedSeatScores as exc:
        return SeatScores("malformed", str(exc))
    left = len(set().union(*named)) - len(grades)
    return SeatScores(
        "ok",
        f"seats not graded alike in every step: {left}" if left else None,
        grades,
    )
