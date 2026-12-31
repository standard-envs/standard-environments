"""Unit tests for shared seat-grade display-precedence and aggregate rules."""

from __future__ import annotations

import math
from decimal import Decimal

import pytest

from ge_api.services.seat_grade_resolution import (
    ResolvedSeatGrade,
    SeatScoreAggregate,
    SeatScoreDisplay,
    aggregate_seat_grades,
    classify_seat_score_aggregate,
    resolve_seat_grade,
)


def test_resolve_seat_grade_known_not_used_always_wins_and_flags_numeric_conflict() -> (
    None
):
    """Inactive seats resolve to not_used even if the grader emitted 0 or a score."""
    plain = resolve_seat_grade(
        activity_state="not_used",
        report_status="ok",
        score=None,
        grader_not_used=True,
    )
    assert plain == ResolvedSeatGrade(
        status="not_used", score=None, conflict=False, activity_state="not_used"
    )

    zero_conflict = resolve_seat_grade(
        activity_state="not_used",
        report_status="ok",
        score=0.0,
        grader_not_used=False,
    )
    assert zero_conflict == ResolvedSeatGrade(
        status="not_used", score=None, conflict=True, activity_state="not_used"
    )

    positive_conflict = resolve_seat_grade(
        activity_state="not_used",
        report_status="ok",
        score=Decimal("0.75"),
        grader_not_used=False,
    )
    assert positive_conflict == ResolvedSeatGrade(
        status="not_used", score=None, conflict=True, activity_state="not_used"
    )

    # Non-ok or absent reports do not produce a grader conflict on inactive seats.
    for report_status in (None, "unavailable", "malformed", "conflict"):
        res = resolve_seat_grade(
            activity_state="not_used",
            report_status=report_status,
            score=0.5,
            grader_not_used=False,
        )
        assert res == ResolvedSeatGrade(
            status="not_used", score=None, conflict=False, activity_state="not_used"
        )

    no_grade = resolve_seat_grade(
        activity_state="not_used",
        has_counted_grade=False,
        report_status="ok",
        score=0.5,
    )
    assert no_grade == ResolvedSeatGrade(
        status="not_used", score=None, conflict=False, activity_state="not_used"
    )


def test_resolve_seat_grade_used_scored_preserves_zero_and_rejects_bad_values() -> None:
    """Used seats with an ok report and finite score resolve to scored, incl. 0.0."""
    zero = resolve_seat_grade(
        activity_state="used",
        report_status="ok",
        score=0.0,
        grader_not_used=False,
    )
    assert zero == ResolvedSeatGrade(
        status="scored", score=0.0, conflict=False, activity_state="used"
    )

    decimal_score = resolve_seat_grade(
        activity_state="used",
        report_status="ok",
        score=Decimal("0.85"),
        grader_not_used=False,
    )
    assert decimal_score == ResolvedSeatGrade(
        status="scored", score=0.85, conflict=False, activity_state="used"
    )

    for bad_score in (None, True, False, math.nan, math.inf, -math.inf):
        res = resolve_seat_grade(
            activity_state="used",
            report_status="ok",
            score=bad_score,
            grader_not_used=False,
        )
        assert res == ResolvedSeatGrade(
            status="ungraded", score=None, conflict=False, activity_state="used"
        )


def test_resolve_seat_grade_used_grader_not_used_is_conflict() -> None:
    """A worked seat marked not_used by an ok grader resolves to conflict, never 0."""
    conflict = resolve_seat_grade(
        activity_state="used",
        report_status="ok",
        score=None,
        grader_not_used=True,
    )
    assert conflict == ResolvedSeatGrade(
        status="conflict", score=None, conflict=True, activity_state="used"
    )

    # Non-ok report or no counted grade falls back to ungraded, not conflict.
    for report_status in (None, "unavailable", "malformed", "conflict"):
        res = resolve_seat_grade(
            activity_state="used",
            report_status=report_status,
            score=None,
            grader_not_used=True,
        )
        assert res == ResolvedSeatGrade(
            status="ungraded", score=None, conflict=False, activity_state="used"
        )

    assert resolve_seat_grade(
        activity_state="used",
        has_counted_grade=False,
        report_status="ok",
        grader_not_used=True,
    ) == ResolvedSeatGrade(
        status="ungraded", score=None, conflict=False, activity_state="used"
    )


@pytest.mark.parametrize("activity_state", ["unknown", None, "unexpected"])
def test_resolve_seat_grade_unknown_activity_is_always_ungraded(
    activity_state: str | None,
) -> None:
    """Unknown or missing activity stays ungraded regardless of grader output."""
    assert resolve_seat_grade(
        activity_state=activity_state,
        report_status="ok",
        score=0.9,
        grader_not_used=False,
    ) == ResolvedSeatGrade(
        status="ungraded", score=None, conflict=False, activity_state="unknown"
    )
    assert resolve_seat_grade(
        activity_state=activity_state,
        report_status="ok",
        score=None,
        grader_not_used=True,
    ) == ResolvedSeatGrade(
        status="ungraded", score=None, conflict=False, activity_state="unknown"
    )


def test_aggregate_seat_grades_partitions_instances_and_averages_scored_only() -> None:
    """Mean uses only scored used instances; inactive grader scores are excluded."""
    resolved = [
        resolve_seat_grade(activity_state="used", report_status="ok", score=0.0),
        resolve_seat_grade(activity_state="used", report_status="ok", score=0.5),
        resolve_seat_grade(activity_state="used", report_status="ok", score=None),
        resolve_seat_grade(activity_state="not_used", report_status="ok", score=1.0),
        resolve_seat_grade(activity_state="unknown", report_status="ok", score=1.0),
        resolve_seat_grade(
            activity_state="used", report_status="ok", grader_not_used=True
        ),
    ]
    agg = aggregate_seat_grades(resolved)
    assert agg == SeatScoreAggregate(
        seat_score_mean=0.25,
        seat_scored_count=2,
        seat_used_ungraded_count=1,
        seat_not_used_count=1,
        seat_unknown_count=1,
        seat_conflict_count=1,
    )


#: Shared cross-language parity cases mirrored in web/src/data/analyze-board.test.ts.
DISPLAY_CASES: tuple[tuple[dict[str, float | int | None], str, float | None], ...] = (
    # All known inactive (including stray grader score counted in seat_not_used_count).
    (
        {
            "seat_score_mean": None,
            "seat_scored_count": 0,
            "seat_used_ungraded_count": 0,
            "seat_not_used_count": 2,
            "seat_unknown_count": 0,
            "seat_conflict_count": 0,
        },
        "not_used",
        None,
    ),
    # Mixed not_used + unknown -> ungraded (never "not used").
    (
        {
            "seat_score_mean": None,
            "seat_scored_count": 0,
            "seat_used_ungraded_count": 0,
            "seat_not_used_count": 2,
            "seat_unknown_count": 1,
            "seat_conflict_count": 0,
        },
        "ungraded",
        None,
    ),
    # Mixed not_used + used_ungraded -> ungraded.
    (
        {
            "seat_score_mean": None,
            "seat_scored_count": 0,
            "seat_used_ungraded_count": 1,
            "seat_not_used_count": 2,
            "seat_unknown_count": 0,
            "seat_conflict_count": 0,
        },
        "ungraded",
        None,
    ),
    # Mixed not_used + conflict -> ungraded (never "not used", never 0).
    (
        {
            "seat_score_mean": None,
            "seat_scored_count": 0,
            "seat_used_ungraded_count": 0,
            "seat_not_used_count": 1,
            "seat_unknown_count": 0,
            "seat_conflict_count": 1,
        },
        "ungraded",
        None,
    ),
    # Zero total instances (or pre-S4 missing fields) -> ungraded.
    (
        {
            "seat_score_mean": None,
            "seat_scored_count": 0,
            "seat_used_ungraded_count": 0,
            "seat_not_used_count": 0,
            "seat_unknown_count": 0,
            "seat_conflict_count": 0,
        },
        "ungraded",
        None,
    ),
    # Valid 0.0 score -> scored with 0.0 (never "not used").
    (
        {
            "seat_score_mean": 0.0,
            "seat_scored_count": 1,
            "seat_used_ungraded_count": 0,
            "seat_not_used_count": 2,
            "seat_unknown_count": 0,
            "seat_conflict_count": 0,
        },
        "scored",
        0.0,
    ),
    # Positive score with mixed coverage -> scored with preserved counts.
    (
        {
            "seat_score_mean": 0.75,
            "seat_scored_count": 2,
            "seat_used_ungraded_count": 1,
            "seat_not_used_count": 1,
            "seat_unknown_count": 1,
            "seat_conflict_count": 1,
        },
        "scored",
        0.75,
    ),
)


@pytest.mark.parametrize(("counts", "expected_kind", "expected_score"), DISPLAY_CASES)
def test_classify_seat_score_aggregate_display_rules(
    counts: dict[str, float | int | None],
    expected_kind: str,
    expected_score: float | None,
) -> None:
    """Display rules separate not_used, scored (including 0.0), and ungraded."""
    display = classify_seat_score_aggregate(
        seat_score_mean=counts["seat_score_mean"],
        seat_scored_count=int(counts["seat_scored_count"] or 0),
        seat_used_ungraded_count=int(counts["seat_used_ungraded_count"] or 0),
        seat_not_used_count=int(counts["seat_not_used_count"] or 0),
        seat_unknown_count=int(counts["seat_unknown_count"] or 0),
        seat_conflict_count=int(counts["seat_conflict_count"] or 0),
    )
    assert display == SeatScoreDisplay(
        kind=expected_kind,  # type: ignore[arg-type]
        score=expected_score,
        graded_count=int(counts["seat_scored_count"] or 0),
        used_ungraded_count=int(counts["seat_used_ungraded_count"] or 0),
        not_used_count=int(counts["seat_not_used_count"] or 0),
        unknown_count=int(counts["seat_unknown_count"] or 0),
        conflict_count=int(counts["seat_conflict_count"] or 0),
    )
