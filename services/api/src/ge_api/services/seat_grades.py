"""Each seat's own score, stored under the grading trial that gave it."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import TrialSeatGrade, TrialSeatGradeReport
from ge_cli_core.harbor.seat_scores import SeatScores, parse_seat_scores


async def store_seat_grades(
    session: AsyncSession,
    trial_id: UUID,
    trial_result: Mapping[str, Any],
    *,
    grade_status: str | None,
    roster: Collection[str],
    scrub: Callable[[str], str],
) -> None:
    """Replace what this grade said of each seat of the *roster*, named there as *scrub*
    leaves it. No other trial's grade is read or written, so a regrade can have none."""
    await session.execute(
        sa.delete(TrialSeatGradeReport).where(
            TrialSeatGradeReport.grade_trial_id == trial_id
        )
    )
    found = parse_seat_scores(trial_result, roster, lambda seat: scrub(seat).strip())
    if found is None:
        return
    if grade_status != "complete":
        found = SeatScores(
            "unavailable", f"the grade is {grade_status or 'unfinished'}"
        )
    await session.execute(
        sa.insert(TrialSeatGradeReport).values(
            grade_trial_id=trial_id,
            contract_version=found.version,
            status=found.status,
            detail=found.detail,
        )
    )
    if found.grades:
        await session.execute(
            sa.insert(TrialSeatGrade).values(
                [
                    {
                        "grade_trial_id": trial_id,
                        "seat_name": grade.seat_name,
                        "score": grade.score,
                        "grader_not_used": grade.score is None,
                    }
                    for grade in found.grades
                ]
            )
        )


async def withdraw_seat_grades(session: AsyncSession, trial_id: UUID) -> None:
    """Leave a grade whose attempt failed after it was stored without seat scores."""
    await session.execute(
        sa.delete(TrialSeatGrade).where(TrialSeatGrade.grade_trial_id == trial_id)
    )
    await session.execute(
        sa.update(TrialSeatGradeReport)
        .where(TrialSeatGradeReport.grade_trial_id == trial_id)
        .values(
            status="unavailable",
            detail="the grade is errored",
            updated_at=sa.func.now(),
        )
    )
