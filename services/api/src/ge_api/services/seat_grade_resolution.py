"""Shared pure seat-grade display-precedence and Analyze aggregation rules."""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from statistics import fmean
from typing import Literal

ActivityState = Literal["used", "not_used", "unknown"]
SeatScoreStatus = Literal["scored", "not_used", "conflict", "ungraded"]
SeatScoreDisplayKind = Literal["scored", "not_used", "ungraded"]


@dataclass(frozen=True, slots=True)
class ResolvedSeatGrade:
    """Resolved display state for one root seat against one counted grade."""

    status: SeatScoreStatus
    score: float | None
    conflict: bool = False
    activity_state: ActivityState = "unknown"


@dataclass(frozen=True, slots=True)
class SeatScoreAggregate:
    """Aggregated seat-score mean and mutually exclusive coverage counts."""

    seat_score_mean: float | None
    seat_scored_count: int
    seat_used_ungraded_count: int
    seat_not_used_count: int
    seat_unknown_count: int
    seat_conflict_count: int


@dataclass(frozen=True, slots=True)
class SeatScoreDisplay:
    """Display verdict for an aggregated seat-score row."""

    kind: SeatScoreDisplayKind
    score: float | None
    graded_count: int
    used_ungraded_count: int
    not_used_count: int
    unknown_count: int
    conflict_count: int


def _normalize_activity(activity_state: str | None) -> ActivityState:
    """Collapse missing or unrecognized root activity values to unknown."""
    if activity_state == "used":
        return "used"
    if activity_state == "not_used":
        return "not_used"
    return "unknown"


def _finite_score(value: float | int | Decimal | None) -> float | None:
    """Return a finite float score, rejecting booleans and non-finite numbers."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, Decimal):
        value = float(value)
    if not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def resolve_seat_grade(
    *,
    activity_state: str | None,
    has_counted_grade: bool = True,
    report_status: str | None = None,
    score: float | int | Decimal | None = None,
    grader_not_used: bool = False,
) -> ResolvedSeatGrade:
    """Apply the 4-tier display precedence for a root seat and counted grade."""
    activity = _normalize_activity(activity_state)
    ok_report = bool(has_counted_grade) and report_status == "ok"
    is_not_used_marker = ok_report and bool(grader_not_used)
    finite = _finite_score(score) if (ok_report and not is_not_used_marker) else None

    if activity == "not_used":
        return ResolvedSeatGrade(
            status="not_used",
            score=None,
            conflict=finite is not None,
            activity_state="not_used",
        )
    if activity == "used":
        if finite is not None:
            return ResolvedSeatGrade(
                status="scored",
                score=finite,
                conflict=False,
                activity_state="used",
            )
        if is_not_used_marker:
            return ResolvedSeatGrade(
                status="conflict",
                score=None,
                conflict=True,
                activity_state="used",
            )
        return ResolvedSeatGrade(
            status="ungraded",
            score=None,
            conflict=False,
            activity_state="used",
        )
    return ResolvedSeatGrade(
        status="ungraded",
        score=None,
        conflict=False,
        activity_state="unknown",
    )


def aggregate_seat_grades(
    resolved: Iterable[ResolvedSeatGrade],
) -> SeatScoreAggregate:
    """Aggregate resolved seat grades into a scored mean and coverage counts."""
    scores: list[float] = []
    used_ungraded = 0
    not_used = 0
    unknown = 0
    conflict = 0
    for item in resolved:
        if item.status == "scored" and item.score is not None:
            scores.append(item.score)
        elif item.status == "not_used":
            not_used += 1
        elif item.status == "conflict":
            conflict += 1
        elif item.activity_state == "used":
            used_ungraded += 1
        else:
            unknown += 1
    return SeatScoreAggregate(
        seat_score_mean=fmean(scores) if scores else None,
        seat_scored_count=len(scores),
        seat_used_ungraded_count=used_ungraded,
        seat_not_used_count=not_used,
        seat_unknown_count=unknown,
        seat_conflict_count=conflict,
    )


def classify_seat_score_aggregate(
    *,
    seat_score_mean: float | int | Decimal | None = None,
    seat_scored_count: int = 0,
    seat_used_ungraded_count: int = 0,
    seat_not_used_count: int = 0,
    seat_unknown_count: int = 0,
    seat_conflict_count: int = 0,
) -> SeatScoreDisplay:
    """Classify an aggregated Analyze row into scored, not_used, or ungraded."""
    scored = max(int(seat_scored_count), 0)
    used_ungraded = max(int(seat_used_ungraded_count), 0)
    not_used = max(int(seat_not_used_count), 0)
    unknown = max(int(seat_unknown_count), 0)
    conflict = max(int(seat_conflict_count), 0)
    mean = _finite_score(seat_score_mean)
    if scored > 0 and mean is not None:
        return SeatScoreDisplay(
            kind="scored",
            score=mean,
            graded_count=scored,
            used_ungraded_count=used_ungraded,
            not_used_count=not_used,
            unknown_count=unknown,
            conflict_count=conflict,
        )
    if (
        scored == 0
        and used_ungraded == 0
        and unknown == 0
        and conflict == 0
        and not_used > 0
    ):
        return SeatScoreDisplay(
            kind="not_used",
            score=None,
            graded_count=0,
            used_ungraded_count=0,
            not_used_count=not_used,
            unknown_count=0,
            conflict_count=0,
        )
    return SeatScoreDisplay(
        kind="ungraded",
        score=None,
        graded_count=scored,
        used_ungraded_count=used_ungraded,
        not_used_count=not_used,
        unknown_count=unknown,
        conflict_count=conflict,
    )
