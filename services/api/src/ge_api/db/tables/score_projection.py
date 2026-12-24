"""Stored trial, grade and job outcomes, projected from source rows in the transaction
that changes them."""

from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at, digest_check


class TrialOutcome(Base):
    """One harbor_run trial as every scoring reader sees it: eligibility, outcome
    class, both reward rules and the sample-order key, never edited by hand."""

    __tablename__ = "trial_outcomes"
    __table_args__ = (
        sa.CheckConstraint(
            "outcome_class IN ('failed','void','scored','unscored')",
            name="outcome_class",
        ),
        sa.CheckConstraint(
            "failure_class IN ('system','agent','grader')", name="failure_class"
        ),
        sa.Index("ix_trial_outcomes_family", "task_org", "task_name"),
        sa.Index("ix_trial_outcomes_job", "job_id"),
        sa.Index("ix_trial_outcomes_root_trial_id", "root_trial_id"),
        sa.Index("ix_trial_outcomes_root_agent_job_id", "root_agent_job_id"),
        sa.Index(
            "ix_trial_outcomes_eligible_config",
            "evaluation_config_digest",
            postgresql_where=sa.text("eligible"),
        ),
    )
    trial_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("trials.trial_id", ondelete="CASCADE"), primary_key=True
    )
    job_id: Mapped[UUID] = mapped_column(sa.Uuid)
    task_id: Mapped[UUID] = mapped_column(sa.Uuid)
    task_org: Mapped[str] = mapped_column(sa.Text)
    task_name: Mapped[str] = mapped_column(sa.Text)
    task_version: Mapped[int] = mapped_column(sa.Integer)
    task_digest: Mapped[str | None] = mapped_column(sa.Text)
    #: The regrade root: the run this trial's grade belongs to.
    root_trial_id: Mapped[UUID] = mapped_column(sa.Uuid)
    authoritative: Mapped[bool] = mapped_column(sa.Boolean)
    eligible: Mapped[bool] = mapped_column(sa.Boolean)
    outcome_class: Mapped[str] = mapped_column(sa.Text)
    #: Of a failed trial only: whose failure it was, by `board_inputs.class_of_failure`.
    failure_class: Mapped[str | None] = mapped_column(sa.Text)
    no_answer: Mapped[bool] = mapped_column(sa.Boolean)
    refusal: Mapped[bool] = mapped_column(
        sa.Boolean, server_default=sa.false(), default=False
    )
    score_reward: Mapped[float | None] = mapped_column(sa.Float)
    display_reward: Mapped[float | None] = mapped_column(sa.Float)
    #: Whether the task's pass dimension reached 1 (the pass@k measure), not its score.
    solved: Mapped[bool | None] = mapped_column(sa.Boolean)
    evaluation_config_digest: Mapped[str | None] = mapped_column(sa.Text)
    contributor_user_id: Mapped[str | None] = mapped_column(sa.Text)
    #: Sample order (eligible only): agent-root finish, root agent job, root finish,
    #: `root_trial_id`; the round statement ranks, `eligible_round_trials` re-sorts.
    order_started_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True)
    )
    root_agent_job_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    root_finished_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True)
    )
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    cost_usd: Mapped[float | None] = mapped_column(sa.Float)
    runtime_seconds: Mapped[float | None] = mapped_column(sa.Float)
    is_imported: Mapped[bool | None] = mapped_column(sa.Boolean)
    attempt_count: Mapped[int | None] = mapped_column(sa.Integer)
    #: Retained usage of this run's agent lineage: one per RETAINED_METRIC_FIELDS.
    retained_total_trajectories: Mapped[int | None] = mapped_column(sa.BigInteger)
    retained_observed_trajectories: Mapped[int | None] = mapped_column(sa.BigInteger)
    retained_estimated_trajectories: Mapped[int | None] = mapped_column(sa.BigInteger)
    retained_estimated_cost_usd: Mapped[float | None] = mapped_column(sa.Float)
    retained_known_prompt_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    retained_prompt_tokens_covered_trajectories: Mapped[int | None] = mapped_column(
        sa.BigInteger
    )
    retained_known_cached_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    retained_cached_tokens_covered_trajectories: Mapped[int | None] = mapped_column(
        sa.BigInteger
    )
    retained_known_completion_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    retained_completion_tokens_covered_trajectories: Mapped[int | None] = mapped_column(
        sa.BigInteger
    )
    retained_known_cost_usd: Mapped[float | None] = mapped_column(sa.Float)
    retained_cost_usd_covered_trajectories: Mapped[int | None] = mapped_column(
        sa.BigInteger
    )
    #: And one per RETAINED_METRIC_LABELS, saying how far those totals can be trusted.
    retained_pricing_basis: Mapped[str | None] = mapped_column(sa.Text)
    retained_recorded_cost_scope: Mapped[str | None] = mapped_column(sa.Text)
    retained_missing_trajectory_inventory: Mapped[bool | None] = mapped_column(
        sa.Boolean
    )
    #: A terminal failure or ungraded attempt the run-scores page counts as an error.
    ungraded: Mapped[bool] = mapped_column(
        sa.Boolean, default=False, server_default=sa.false()
    )
    #: On a run's root trial: the measurements and agent receipts usage is summed from.
    usage: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    projected_at: Mapped[datetime] = created_at()


class TrialMetricValue(Base):
    """One registry metric of one trial, projected beside its outcome; a metric the
    trial did not record has no row, and `complete` marks a partly measured value."""

    __tablename__ = "trial_metric_values"
    trial_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("trials.trial_id", ondelete="CASCADE"), primary_key=True
    )
    metric_key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    value: Mapped[float] = mapped_column(sa.Float)
    complete: Mapped[bool] = mapped_column(sa.Boolean)


class TrialGrade(Base):
    """One grade of one run. A regrade adds a row and keeps the earlier ones, failed
    ones included; `counted` marks the grade the run is scored by."""

    __tablename__ = "trial_grades"
    __table_args__ = (
        sa.Index("ix_trial_grades_run", "run_trial_id"),
        digest_check("grader_task_digest"),
    )
    grade_trial_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("trials.trial_id", ondelete="CASCADE"), primary_key=True
    )
    run_trial_id: Mapped[UUID] = mapped_column(sa.Uuid)
    grading_job_id: Mapped[UUID] = mapped_column(sa.Uuid)
    reward: Mapped[float | None] = mapped_column(sa.Float)
    status: Mapped[str] = mapped_column(sa.Text)
    submitted_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    counted: Mapped[bool] = mapped_column(sa.Boolean)
    #: Grader rubric digest and revision so regrades keep both revisions distinct.
    grader_task_digest: Mapped[str | None] = mapped_column(sa.Text)
    rubric_revision: Mapped[str | None] = mapped_column(sa.Text)


class JobOutcome(Base):
    """One harbor_run job within one task family, as run lists and catalog counts
    read it; an imported job holding several tasks has a row per family."""

    __tablename__ = "job_outcomes"
    job_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"), primary_key=True
    )
    task_org: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    task_name: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    eligible: Mapped[bool] = mapped_column(sa.Boolean)
    best_display_reward: Mapped[float | None] = mapped_column(sa.Float)
    #: Whether any trial the best grade is drawn from is solved (the pass@k measure).
    solved: Mapped[bool | None] = mapped_column(sa.Boolean)
    trial_count: Mapped[int] = mapped_column(sa.Integer)
    graded_count: Mapped[int] = mapped_column(sa.Integer)
    projected_at: Mapped[datetime] = created_at()


class ScoreRefreshQueue(Base):
    """One source change, appended by triggers in the writing transaction and projected
    before it commits; a row that outlives its commit failed to project."""

    __tablename__ = "score_refresh_queue"
    __table_args__ = (
        sa.Index("ix_score_refresh_queue_family", "task_org", "task_name"),
        sa.Index("ix_score_refresh_queue_xact", "xact_id"),
    )
    queue_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(always=True), primary_key=True
    )
    task_org: Mapped[str] = mapped_column(sa.Text)
    task_name: Mapped[str] = mapped_column(sa.Text)
    #: The changed job; NULL when the change touches the whole family (a task row).
    job_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    #: The writing transaction, so its commit projects only its own changes.
    xact_id: Mapped[int] = mapped_column(
        sa.BigInteger, server_default=sa.text("txid_current()")
    )
    #: Whether the statement that queued it inserted, which removes and hides nothing.
    queued_by_insert: Mapped[bool] = mapped_column(
        sa.Boolean, server_default=sa.text("false")
    )
    #: Whether it waits for the drain even alone: a reader-access change, whose request
    #: may hold the board-key lock (STA-316), or, naming a job, a metric re-read.
    drain_only: Mapped[bool] = mapped_column(
        sa.Boolean, server_default=sa.text("false")
    )
    queued_at: Mapped[datetime] = created_at()
    failed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(sa.Text)
