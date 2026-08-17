"""Ground-truth grades and calibration -- SPEC 7.1 category B.

This is the moat, so it is worth being precise about what it is.

Harbor computes rewards. Rewardkit emits `reward-details.json` with per-criterion
scores and judge reasoning. Nobody upstream measures whether the grader was
*right*. We do: a human grades the same trial against the same criterion ids,
and the agreement between those two numbers, tracked over time, is what a lab is
actually buying (SPEC 5.2 item 3).

The join is the whole design. `GtGrade` keys on `(trial_id, criterion_id)`
because that is exactly what rewardkit emits -- had we invented our own grading
taxonomy, judge-vs-GT agreement would not be computable at all, only estimable.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field


class GtGrade(BaseModel):
    """A human's score for one criterion on one trial.

    `criterion_id` must match the id rewardkit wrote into
    `reward-details.json`. Nothing enforces that at the type level -- only the
    join does, loudly, by returning nothing.
    """

    grade_id: UUID
    trial_id: UUID  # -> TrialRecord.trial_id
    criterion_id: str  # rewardkit's criterion id, verbatim
    dimension: str | None = None  # reward dimension the criterion belongs to
    score: float
    #: Set when the criterion is `type = binary`, so agreement can be computed
    #: as accuracy rather than correlation. Likert criteria leave it null.
    is_binary: bool = False
    grader_id: str  # -> User.user_id, holds CAN_REVIEW
    rationale: str | None = None
    #: Human disagreement with the judge is signal, but so is human
    #: uncertainty. A grader who is unsure should say so rather than guess,
    #: because a coin-flip GT grade poisons the calibration number.
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    created_at: datetime | None = None


class CalibrationPoint(BaseModel):
    """One judge-score / GT-score pair.

    Raw observations, kept rather than only aggregated: an agreement number
    that cannot be drilled into is a number nobody trusts, and the disagreeing
    pairs are exactly what a criterion author needs to fix a rubric.
    """

    trial_id: UUID
    criterion_id: str
    judge_score: float
    gt_score: float
    task_id: UUID | None = None
    model_name: str | None = None  # the graded trial's model, not the judge's
    judge_name: str | None = None  # e.g. "claude-code" for an agent judge
    observed_at: datetime | None = None

    @property
    def delta(self) -> float:
        return self.judge_score - self.gt_score

    @property
    def agrees(self) -> bool:
        """Exact agreement. Meaningful for binary criteria; for likert scales
        use `delta` and let the report decide what tolerance means."""
        return self.judge_score == self.gt_score


class CalibrationSummary(BaseModel):
    """Agreement for one criterion over one window.

    Per-criterion rather than per-task because that is the level a fix happens
    at: you cannot repair "this task grades badly", you repair the rubric for
    the criterion that disagreed.
    """

    criterion_id: str
    window_start: datetime
    window_end: datetime
    n_points: int
    agreement_rate: float | None = None  # binary criteria
    mean_absolute_error: float | None = None  # likert criteria
    #: Signed mean of `delta`. Direction matters more than magnitude here: a
    #: judge that is consistently generous is a different (and more dangerous)
    #: failure than one that is merely noisy.
    mean_bias: float | None = None
    task_id: UUID | None = None
    contributor_id: str | None = None
