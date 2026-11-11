"""Category B -- version-bound diagnostic evidence (SPEC 8.4f)."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp, created_at, digest_check, pg_enum
from ge_core.models.diagnostics import (
    FailureAttributionBucket,
    HintCurveShape,
    HintRung,
    MeasurementStatus,
)
from ge_core.models.market import CredentialSource
from ge_core.models.task import GateError, GateOutcome, GateRung


def _id() -> Mapped[UUID]:
    return mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )


def _task_id() -> Mapped[UUID | None]:
    return mapped_column(
        sa.Uuid, sa.ForeignKey("tasks.task_id", ondelete="SET NULL"), index=True
    )


def _digest() -> Mapped[str]:
    return mapped_column(
        sa.Text,
        sa.ForeignKey("tasks.digest", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )


class DiagnosticModelSet(Base):
    """An immutable, ordered model cohort used by a diagnostic run."""

    __tablename__ = "diagnostic_model_sets"
    __table_args__ = (
        sa.UniqueConstraint("name", "version"),
        sa.CheckConstraint("version >= 1", name="version_positive"),
        sa.CheckConstraint("n_members > 0", name="n_members_positive"),
        sa.CheckConstraint("btrim(name) <> ''", name="name_nonblank"),
    )

    model_set_id: Mapped[UUID] = _id()
    name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    version: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    n_members: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    created_at: Mapped[datetime] = created_at()


class DiagnosticModelSetMember(Base):
    """One exact canonical model in an ordered model set."""

    __tablename__ = "diagnostic_model_set_members"
    __table_args__ = (
        sa.UniqueConstraint("model_set_id", "model_id"),
        sa.UniqueConstraint("model_set_id", "ordinal"),
        sa.CheckConstraint("ordinal >= 0", name="ordinal_non_negative"),
    )

    member_id: Mapped[UUID] = _id()
    model_set_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("diagnostic_model_sets.model_set_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    model_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("models.model_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    ordinal: Mapped[int] = mapped_column(sa.Integer, nullable=False)


class HintCurveRun(Base):
    __tablename__ = "hint_curve_runs"
    __table_args__ = (
        digest_check("digest"),
        sa.CheckConstraint("n_points > 0", name="n_points_positive"),
        sa.CheckConstraint("n_summaries > 0", name="n_summaries_positive"),
    )

    run_id: Mapped[UUID] = _id()
    digest: Mapped[str] = _digest()
    task_id: Mapped[UUID | None] = _task_id()
    model_set_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("diagnostic_model_sets.model_set_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    started_at: Mapped[datetime | None] = mapped_column(Timestamp)
    n_points: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    n_summaries: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    completed_at: Mapped[datetime] = created_at()


class HintCurvePoint(Base):
    __tablename__ = "hint_curve_points"
    __table_args__ = (
        sa.UniqueConstraint("run_id", "member_id", "agent_name", "rung"),
        sa.CheckConstraint("n_runs >= 3", name="n_runs_statistical_floor"),
        sa.CheckConstraint("btrim(agent_name) <> ''", name="agent_name_nonblank"),
        sa.CheckConstraint(
            "btrim(aggregation_method) <> ''", name="aggregation_method_nonblank"
        ),
        sa.CheckConstraint(
            "aggregate_score NOT IN ('NaN'::float8, 'Infinity'::float8, "
            "'-Infinity'::float8)",
            name="aggregate_score_finite",
        ),
    )

    point_id: Mapped[UUID] = _id()
    run_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("hint_curve_runs.run_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    member_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("diagnostic_model_set_members.member_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    agent_name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    rung: Mapped[HintRung] = mapped_column(
        pg_enum(HintRung, "hint_rung"), nullable=False
    )
    n_runs: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    aggregate_score: Mapped[float] = mapped_column(sa.Float, nullable=False)
    aggregation_method: Mapped[str] = mapped_column(sa.Text, nullable=False)


class HintCurvePointEvidence(Base):
    __tablename__ = "hint_curve_point_evidence"
    __table_args__ = (
        sa.UniqueConstraint("run_id", "trial_id"),
        sa.CheckConstraint(
            "score NOT IN ('NaN'::float8, 'Infinity'::float8, '-Infinity'::float8)",
            name="score_finite",
        ),
    )

    run_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("hint_curve_runs.run_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    point_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("hint_curve_points.point_id", ondelete="CASCADE"),
        primary_key=True,
    )
    trial_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trials.trial_id", ondelete="RESTRICT"),
        primary_key=True,
        index=True,
    )
    score: Mapped[float] = mapped_column(sa.Float, nullable=False)


class HintCurveSummary(Base):
    __tablename__ = "hint_curve_summaries"
    __table_args__ = (
        sa.UniqueConstraint("run_id", "member_id"),
        sa.CheckConstraint(
            "cross_agent_variance_l2 IS NULL OR cross_agent_variance_l2 >= 0",
            name="cross_agent_variance_l2_non_negative",
        ),
        sa.CheckConstraint(
            "cross_agent_variance_l2 IS NULL OR cross_agent_variance_l2 NOT IN "
            "('NaN'::float8, 'Infinity'::float8, '-Infinity'::float8)",
            name="cross_agent_variance_l2_finite",
        ),
    )

    summary_id: Mapped[UUID] = _id()
    run_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("hint_curve_runs.run_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    member_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("diagnostic_model_set_members.member_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    curve_shape: Mapped[HintCurveShape] = mapped_column(
        pg_enum(HintCurveShape, "hint_curve_shape"), nullable=False
    )
    rung_at_first_pass: Mapped[HintRung | None] = mapped_column(
        pg_enum(HintRung, "hint_rung")
    )
    cross_agent_variance_l2: Mapped[float | None] = mapped_column(sa.Float)
    computed_at: Mapped[datetime] = created_at()


class FailureAttributionRun(Base):
    __tablename__ = "failure_attribution_runs"
    __table_args__ = (
        digest_check("digest"),
        sa.CheckConstraint(
            "btrim(aggregation_method) <> ''", name="aggregation_method_nonblank"
        ),
        sa.CheckConstraint("n_attributions > 0", name="n_attributions_positive"),
    )

    run_id: Mapped[UUID] = _id()
    digest: Mapped[str] = _digest()
    task_id: Mapped[UUID | None] = _task_id()
    model_set_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("diagnostic_model_sets.model_set_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    aggregation_method: Mapped[str] = mapped_column(sa.Text, nullable=False)
    n_attributions: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    completed_at: Mapped[datetime] = created_at()


class FailureAttribution(Base):
    __tablename__ = "failure_attributions"
    __table_args__ = (
        sa.UniqueConstraint("run_id", "trial_id"),
        sa.CheckConstraint("btrim(mode) <> ''", name="mode_nonblank"),
        sa.CheckConstraint("btrim(reasoning) <> ''", name="reasoning_nonblank"),
        sa.CheckConstraint(
            "cross_model_agreement >= 0 AND cross_model_agreement <= 1",
            name="cross_model_agreement_range",
        ),
        sa.CheckConstraint(
            "cross_model_agreement NOT IN "
            "('NaN'::float8, 'Infinity'::float8, '-Infinity'::float8)",
            name="cross_model_agreement_finite",
        ),
    )

    attribution_id: Mapped[UUID] = _id()
    run_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("failure_attribution_runs.run_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    trial_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trials.trial_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    bucket: Mapped[FailureAttributionBucket] = mapped_column(
        pg_enum(FailureAttributionBucket, "failure_attribution_bucket"),
        nullable=False,
    )
    mode: Mapped[str] = mapped_column(sa.Text, nullable=False)
    reasoning: Mapped[str] = mapped_column(sa.Text, nullable=False)
    cross_model_agreement: Mapped[float] = mapped_column(sa.Float, nullable=False)
    attributed_at: Mapped[datetime] = created_at()


class DiscriminationRun(Base):
    __tablename__ = "discrimination_runs"
    __table_args__ = (
        digest_check("digest"),
        sa.CheckConstraint(
            "btrim(aggregation_method) <> ''", name="aggregation_method_nonblank"
        ),
    )

    run_id: Mapped[UUID] = _id()
    digest: Mapped[str] = _digest()
    task_id: Mapped[UUID | None] = _task_id()
    model_set_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("diagnostic_model_sets.model_set_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    aggregation_method: Mapped[str] = mapped_column(sa.Text, nullable=False)
    completed_at: Mapped[datetime] = created_at()


class DiscriminationResult(Base):
    __tablename__ = "discrimination_results"
    __table_args__ = (
        sa.CheckConstraint(
            "(status = 'measured' AND value IS NOT NULL AND reason IS NULL) OR "
            "(status = 'not_measured' AND value IS NULL AND reason IS NOT NULL "
            "AND btrim(reason) <> '')",
            name="measurement_shape",
        ),
        sa.CheckConstraint(
            "(status = 'measured' AND n_evidence > 0) OR "
            "(status = 'not_measured' AND n_evidence = 0)",
            name="evidence_count_shape",
        ),
        sa.CheckConstraint("n_evidence >= 0", name="n_evidence_non_negative"),
        sa.CheckConstraint(
            "value IS NULL OR value NOT IN "
            "('NaN'::float8, 'Infinity'::float8, '-Infinity'::float8)",
            name="value_finite",
        ),
    )

    result_id: Mapped[UUID] = _id()
    run_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("discrimination_runs.run_id", ondelete="RESTRICT"),
        nullable=False,
        unique=True,
    )
    status: Mapped[MeasurementStatus] = mapped_column(
        pg_enum(MeasurementStatus, "measurement_status"), nullable=False
    )
    value: Mapped[float | None] = mapped_column(sa.Float)
    reason: Mapped[str | None] = mapped_column(sa.Text)
    n_evidence: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    computed_at: Mapped[datetime] = created_at()


class DiscriminationEvidence(Base):
    __tablename__ = "discrimination_evidence"
    __table_args__ = (
        sa.CheckConstraint(
            "score NOT IN ('NaN'::float8, 'Infinity'::float8, '-Infinity'::float8)",
            name="score_finite",
        ),
    )

    result_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("discrimination_results.result_id", ondelete="CASCADE"),
        primary_key=True,
    )
    trial_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trials.trial_id", ondelete="RESTRICT"),
        primary_key=True,
        index=True,
    )
    member_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("diagnostic_model_set_members.member_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    score: Mapped[float] = mapped_column(sa.Float, nullable=False)


class GateHistory(Base):
    __tablename__ = "gate_history"
    __table_args__ = (
        digest_check("digest"),
        sa.UniqueConstraint(
            "history_id", "task_id", name="uq_gate_history_history_id_task_id"
        ),
        sa.UniqueConstraint(
            "history_id",
            "draft_revision_id",
            name="uq_gate_history_history_id_draft_revision_id",
        ),
        sa.CheckConstraint(
            "num_nonnulls(task_id, draft_revision_id) BETWEEN 1 AND 2",
            name="one_or_two_subjects",
        ),
        sa.ForeignKeyConstraint(
            ("task_id", "digest"),
            ("tasks.task_id", "tasks.digest"),
            name="fk_gate_history_task_digest",
            ondelete="RESTRICT",
        ),
        sa.Index(
            "uq_gate_history_promoted_task",
            "task_id",
            unique=True,
            postgresql_where=sa.text("draft_revision_id IS NOT NULL"),
        ),
        sa.ForeignKeyConstraint(
            ("draft_revision_id", "digest"),
            ("draft_revisions.revision_id", "draft_revisions.harbor_digest"),
            name="fk_gate_history_draft_revision_digest",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ("task_id", "draft_revision_id", "digest"),
            ("tasks.task_id", "tasks.source_draft_revision_id", "tasks.digest"),
            name="fk_gate_history_promoted_task_source",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "gate_error IS NOT NULL OR gate_error_detail IS NULL",
            name="gate_error_detail_requires_code",
        ),
        sa.CheckConstraint("n_rungs > 0 AND n_rungs <= 2", name="n_rungs_range"),
    )

    history_id: Mapped[UUID] = _id()
    digest: Mapped[str] = mapped_column(sa.Text, nullable=False, index=True)
    task_id: Mapped[UUID | None] = mapped_column(sa.Uuid, index=True)
    draft_revision_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, nullable=True, index=True
    )
    checked_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    outcome: Mapped[GateOutcome] = mapped_column(
        pg_enum(GateOutcome, "gate_outcome"), nullable=False
    )
    canary_present: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    schema_valid: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    quality_check_passed: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    quality_check_notes: Mapped[str | None] = mapped_column(sa.Text)
    gate_error: Mapped[GateError | None] = mapped_column(
        pg_enum(GateError, "gate_error")
    )
    gate_error_detail: Mapped[str | None] = mapped_column(sa.Text)
    n_rungs: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    recorded_at: Mapped[datetime] = created_at()


class GateHistoryRung(Base):
    __tablename__ = "gate_history_rungs"
    __table_args__ = (
        sa.UniqueConstraint("history_id", "rung"),
        sa.UniqueConstraint("job_id", "rung", name="uq_gate_history_rungs_job_id_rung"),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["job_submissions.job_id"],
            name="fk_gate_history_rungs_job_submission",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["validity_gate_runs.job_id"],
            name="fk_gate_history_rungs_validity_gate_run",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("exceptions >= 0", name="exceptions_non_negative"),
        sa.CheckConstraint(
            "gate_error IS NOT NULL OR gate_error_detail IS NULL",
            name="gate_error_detail_requires_code",
        ),
        sa.CheckConstraint("n_trials >= 0", name="n_trials_non_negative"),
        sa.CheckConstraint(
            "reward IS NULL OR reward NOT IN "
            "('NaN'::float8, 'Infinity'::float8, '-Infinity'::float8)",
            name="reward_finite",
        ),
    )

    history_rung_id: Mapped[UUID] = _id()
    history_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("gate_history.history_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    rung: Mapped[GateRung] = mapped_column(
        pg_enum(GateRung, "gate_rung"), nullable=False
    )
    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        nullable=False,
        index=True,
    )
    job_credential_source: Mapped[CredentialSource | None] = mapped_column(
        pg_enum(CredentialSource, "credential_source")
    )
    trial_credential_source: Mapped[CredentialSource | None] = mapped_column(
        pg_enum(CredentialSource, "credential_source")
    )
    reward: Mapped[float | None] = mapped_column(sa.Float)
    exceptions: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    gate_error: Mapped[GateError | None] = mapped_column(
        pg_enum(GateError, "gate_error")
    )
    gate_error_detail: Mapped[str | None] = mapped_column(sa.Text)
    n_trials: Mapped[int] = mapped_column(sa.Integer, nullable=False)


class GateHistoryTrial(Base):
    __tablename__ = "gate_history_trials"

    history_rung_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("gate_history_rungs.history_rung_id", ondelete="RESTRICT"),
        primary_key=True,
    )
    trial_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trials.trial_id", ondelete="RESTRICT"),
        primary_key=True,
        index=True,
    )
