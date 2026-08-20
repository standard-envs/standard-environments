"""Category B -- ground-truth grades and calibration (SPEC 5.2 item 3).

This is the moat, so it is worth being precise about what it is.

Harbor computes rewards. Rewardkit emits `reward-details.json` with per-criterion
scores and judge reasoning. **Nobody upstream measures whether the grader was
right.** We do: a human grades the same trial against the same criterion ids,
and the agreement between those two numbers, tracked over time, is what a lab is
actually buying.

The join is the whole design. `gt_grades` keys on `(trial_id, criterion_id)`
because that is exactly what rewardkit emits. Had we invented our own grading
taxonomy, judge-vs-GT agreement would not be computable at all -- only
estimable, which is worth nothing to a customer.

Two tables where SPEC 7.1 names one `calibration`, because `ge_core` models two
distinct things and collapsing them loses the useful half. `calibration_points`
are the raw judge/GT pairs; `calibration_summaries` are windowed aggregates. An
agreement number that cannot be drilled into is a number nobody trusts, and the
disagreeing pairs are exactly what a criterion author needs to fix a rubric.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp, created_at, digest_check


class TrialCriterionResult(Base):
    """One RewardKit criterion outcome, keyed by its upstream identity.

    Criterion ids are stored verbatim because ``gt_grades`` uses the same
    ``(trial_id, criterion_id)`` identity. The dimension remains in the primary
    key because separate rewards may legitimately use the same local id.
    """

    __tablename__ = "trial_criterion_results"
    __table_args__ = (
        sa.CheckConstraint("status IN ('scored', 'errored')", name="status"),
        sa.CheckConstraint(
            "(status = 'scored' AND score IS NOT NULL AND passed IS NOT NULL "
            "AND error IS NULL) OR "
            "(status = 'errored' AND score IS NULL AND passed IS NULL "
            "AND error IS NOT NULL AND btrim(error) <> '')",
            name="outcome_shape",
        ),
        sa.CheckConstraint("weight IS NULL OR weight >= 0", name="weight_nonnegative"),
        sa.CheckConstraint(
            "attempts IS NULL OR attempts >= 0", name="attempts_nonnegative"
        ),
        sa.Index("ix_trial_criterion_results_criterion_id", "criterion_id"),
    )

    trial_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trials.trial_id", ondelete="CASCADE"),
        primary_key=True,
    )
    dimension: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    criterion_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    criterion_name: Mapped[str | None] = mapped_column(sa.Text)
    score: Mapped[float | None] = mapped_column(sa.Float)
    weight: Mapped[float | None] = mapped_column(sa.Float)
    passed: Mapped[bool | None] = mapped_column(sa.Boolean)
    raw: Mapped[str | None] = mapped_column(sa.Text)
    reasoning: Mapped[str | None] = mapped_column(sa.Text)
    description: Mapped[str | None] = mapped_column(sa.Text)
    status: Mapped[str] = mapped_column(sa.Text, nullable=False)
    error: Mapped[str | None] = mapped_column(sa.Text)
    attempts: Mapped[int | None] = mapped_column(sa.Integer)
    kind: Mapped[str | None] = mapped_column(sa.Text)
    judge_agent: Mapped[str | None] = mapped_column(sa.Text)
    judge_model: Mapped[str | None] = mapped_column(sa.Text)


class GtGrade(Base):
    """A human's score for one criterion on one trial.

    `criterion_id` must match the id rewardkit wrote into
    `reward-details.json`. Nothing enforces that at the type level -- only the
    join does, loudly, by returning nothing.

    The unique constraint includes `grader_id`: two reviewers grading the same
    criterion is a signal we want (inter-rater agreement), not a conflict to
    reject. One reviewer grading it twice is the mistake, and that is what the
    constraint catches.
    """

    __tablename__ = "gt_grades"
    __table_args__ = (
        sa.UniqueConstraint("trial_id", "criterion_id", "grader_id"),
        sa.CheckConstraint(
            "confidence IS NULL OR (confidence >= 0.0 AND confidence <= 1.0)",
            name="confidence_range",
        ),
        # A binary criterion scored 0.5 is a grader misusing the scale, and it
        # poisons agreement-as-accuracy downstream.
        sa.CheckConstraint(
            "NOT is_binary OR score IN (0.0, 1.0)",
            name="binary_score_is_zero_or_one",
        ),
        sa.Index("ix_gt_grades_criterion_id", "criterion_id"),
    )

    grade_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    trial_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trials.trial_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    #: Rewardkit's criterion id, verbatim. Never normalized, never prefixed --
    #: the moment we decorate it, the join stops working.
    criterion_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The reward dimension the criterion belongs to (the `tests/`
    #: subdirectory), so agreement can be reported per dimension.
    dimension: Mapped[str | None] = mapped_column(sa.Text)
    score: Mapped[float] = mapped_column(sa.Float, nullable=False)
    #: Set when the criterion is `type = binary`, so agreement is computed as
    #: accuracy rather than correlation. Likert criteria leave it false.
    is_binary: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    grader_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    rationale: Mapped[str | None] = mapped_column(sa.Text)
    #: Human disagreement with the judge is signal; so is human uncertainty. A
    #: grader who is unsure should say so rather than guess, because a
    #: coin-flip GT grade poisons the calibration number it feeds.
    confidence: Mapped[float | None] = mapped_column(sa.Float)
    created_at: Mapped[datetime] = created_at()


class CalibrationPoint(Base):
    """One judge-score / GT-score pair.

    Kept as raw observations rather than only aggregated, because the
    disagreeing pairs are the product: they are what a criterion author opens
    when agreement drops.
    """

    __tablename__ = "calibration_points"
    __table_args__ = (
        sa.UniqueConstraint("trial_id", "criterion_id", "gt_grade_id"),
        digest_check("task_digest"),
        sa.CheckConstraint(
            "(task_id IS NULL AND task_digest IS NULL) OR "
            "(task_id IS NOT NULL AND task_digest IS NOT NULL)",
            name="task_identity_shape",
        ),
        sa.CheckConstraint(
            "judge_score NOT IN "
            "('NaN'::float8, 'Infinity'::float8, '-Infinity'::float8)",
            name="judge_score_finite",
        ),
        sa.CheckConstraint(
            "gt_score NOT IN ('NaN'::float8, 'Infinity'::float8, '-Infinity'::float8)",
            name="gt_score_finite",
        ),
        sa.Index(
            "ix_calibration_points_criterion_observed", "criterion_id", "observed_at"
        ),
    )

    point_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    trial_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trials.trial_id", ondelete="RESTRICT"),
        nullable=False,
    )
    gt_grade_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("gt_grades.grade_id", ondelete="RESTRICT"),
        nullable=False,
    )
    criterion_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    judge_score: Mapped[float] = mapped_column(sa.Float, nullable=False)
    gt_score: Mapped[float] = mapped_column(sa.Float, nullable=False)
    task_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("tasks.task_id", ondelete="RESTRICT"), index=True
    )
    task_digest: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("tasks.digest", ondelete="RESTRICT"), index=True
    )
    #: The *graded* trial's model, not the judge's. Both matter and confusing
    #: them makes every calibration report wrong in a way that looks plausible.
    model_name: Mapped[str | None] = mapped_column(sa.Text)
    judge_name: Mapped[str | None] = mapped_column(sa.Text)
    observed_at: Mapped[datetime] = created_at()


class CalibrationSummary(Base):
    """Agreement for one criterion over one window.

    Per-criterion rather than per-task because that is the level a fix happens
    at: you cannot repair "this task grades badly", you repair the rubric for
    the criterion that disagreed.
    """

    __tablename__ = "calibration_summaries"
    __table_args__ = (
        # `task_id` and `contributor_id` are nullable, and a plain unique
        # constraint would treat every NULL as distinct -- letting the same
        # platform-wide window be computed twice. NULLS NOT DISTINCT (Postgres
        # 15+) is what makes "one summary per criterion per window" actually
        # true for the ungrouped rows too.
        sa.UniqueConstraint(
            "criterion_id",
            "window_start",
            "window_end",
            "task_id",
            "contributor_id",
            postgresql_nulls_not_distinct=True,
        ),
        sa.CheckConstraint("window_end > window_start", name="window_ordered"),
        sa.CheckConstraint("n_points >= 0", name="n_points_non_negative"),
        sa.CheckConstraint(
            "agreement_rate IS NULL "
            "OR (agreement_rate >= 0.0 AND agreement_rate <= 1.0)",
            name="agreement_rate_range",
        ),
        sa.CheckConstraint(
            "agreement_rate IS NULL OR agreement_rate NOT IN "
            "('NaN'::float8, 'Infinity'::float8, '-Infinity'::float8)",
            name="agreement_rate_finite",
        ),
        sa.CheckConstraint(
            "mean_absolute_error IS NULL OR mean_absolute_error NOT IN "
            "('NaN'::float8, 'Infinity'::float8, '-Infinity'::float8)",
            name="mean_absolute_error_finite",
        ),
        sa.CheckConstraint(
            "mean_bias IS NULL OR mean_bias NOT IN "
            "('NaN'::float8, 'Infinity'::float8, '-Infinity'::float8)",
            name="mean_bias_finite",
        ),
        digest_check("task_digest"),
        sa.CheckConstraint(
            "(task_id IS NULL AND task_digest IS NULL) OR "
            "(task_id IS NOT NULL AND task_digest IS NOT NULL)",
            name="task_identity_shape",
        ),
    )

    summary_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    criterion_id: Mapped[str] = mapped_column(sa.Text, nullable=False, index=True)
    window_start: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    window_end: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    n_points: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    #: Binary criteria report accuracy...
    agreement_rate: Mapped[float | None] = mapped_column(sa.Float)
    #: ...likert criteria report error magnitude. Exactly one is usually set.
    mean_absolute_error: Mapped[float | None] = mapped_column(sa.Float)
    #: Signed mean of (judge - GT). Direction matters more than magnitude here:
    #: a judge that is consistently generous is a different, and more
    #: dangerous, failure than one that is merely noisy.
    mean_bias: Mapped[float | None] = mapped_column(sa.Float)
    task_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("tasks.task_id", ondelete="RESTRICT")
    )
    task_digest: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("tasks.digest", ondelete="RESTRICT"), index=True
    )
    contributor_id: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="CASCADE")
    )
    computed_at: Mapped[datetime] = created_at()
