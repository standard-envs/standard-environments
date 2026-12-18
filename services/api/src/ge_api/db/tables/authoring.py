from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp, created_at, digest_check, pg_enum
from ge_core.models.task import GateError, GateOutcome, gate_outcome

DRAFT_REVISION_APPEND_ONLY_TRIGGER = "trg_draft_revisions_append_only"


class TaskDraft(Base):
    __tablename__ = "task_drafts"
    __table_args__ = (
        digest_check("forked_from_digest"),
        sa.UniqueConstraint("base_task_id"),
        sa.UniqueConstraint("draft_id", "current_revision_id"),
        sa.ForeignKeyConstraint(
            ("draft_id", "current_revision_id"),
            ("draft_revisions.draft_id", "draft_revisions.revision_id"),
            name="fk_task_drafts_current_revision_same_draft",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
            use_alter=True,
        ),
        sa.Index("ix_task_drafts_contributor_created", "contributor_id", "created_at"),
        sa.Index(
            "uq_task_drafts_new_identity",
            "contributor_id",
            "org",
            "name",
            unique=True,
            postgresql_where=sa.text("base_task_id IS NULL"),
        ),
        sa.Index(
            "ix_task_drafts_forked_from_digest",
            "forked_from_digest",
            postgresql_where=sa.text("forked_from_digest IS NOT NULL"),
        ),
        sa.CheckConstraint(
            "base_task_id IS NULL OR forked_from_digest IS NULL",
            name="successor_or_fork",
        ),
    )

    draft_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    contributor_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
    )
    org: Mapped[str] = mapped_column(sa.Text, nullable=False)
    name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    base_task_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("tasks.task_id", ondelete="RESTRICT")
    )
    forked_from_digest: Mapped[str | None] = mapped_column(
        sa.Text,
        sa.ForeignKey(
            "tasks.digest",
            name="fk_task_drafts_forked_from_digest_tasks",
            ondelete="RESTRICT",
        ),
    )
    current_revision_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    #: The fork policy's checked billing organization, carried into the first mint.
    organization_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("organizations.organization_id", ondelete="RESTRICT"),
        nullable=True,
    )
    created_at: Mapped[datetime] = created_at()


class DraftRevision(Base):
    __tablename__ = "draft_revisions"
    __table_args__ = (
        sa.UniqueConstraint("draft_id", "revision_id"),
        sa.UniqueConstraint("draft_id", "sequence"),
        sa.UniqueConstraint(
            "revision_id",
            "harbor_digest",
            name="uq_draft_revisions_revision_id_harbor_digest",
        ),
        sa.UniqueConstraint(
            "revision_id",
            "harbor_digest",
            "manifest_digest",
            name="uq_draft_revisions_revision_harbor_manifest",
        ),
        sa.ForeignKeyConstraint(
            ("draft_id", "parent_revision_id"),
            ("draft_revisions.draft_id", "draft_revisions.revision_id"),
            name="fk_draft_revisions_parent_same_draft",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        sa.CheckConstraint(
            "(sequence = 1 AND parent_revision_id IS NULL) OR "
            "(sequence > 1 AND parent_revision_id IS NOT NULL)",
            name="parent_shape",
        ),
        sa.CheckConstraint("sequence >= 1", name="sequence_positive"),
        digest_check("manifest_digest"),
        digest_check("harbor_digest"),
        sa.Index("ix_draft_revisions_draft_created", "draft_id", "created_at"),
    )

    revision_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    draft_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey(
            "task_drafts.draft_id",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        nullable=False,
    )
    parent_revision_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    sequence: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    manifest_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    harbor_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    created_by: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = created_at()


class DraftRevisionRun(Base):
    """One ordinary Harbor job bound to the exact draft bytes it exercises."""

    __tablename__ = "draft_revision_runs"
    __table_args__ = (
        digest_check("digest"),
        sa.ForeignKeyConstraint(
            ("revision_id", "digest"),
            ("draft_revisions.revision_id", "draft_revisions.harbor_digest"),
            name="fk_draft_revision_runs_revision_digest",
            ondelete="RESTRICT",
        ),
        sa.Index("ix_draft_revision_runs_revision_id", "revision_id"),
    )

    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
        primary_key=True,
    )
    revision_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    digest: Mapped[str] = mapped_column(sa.Text, nullable=False)


class DraftRevisionGateResult(Base):
    """Mutable gate projection for one exact immutable draft revision."""

    __tablename__ = "draft_revision_gate_results"
    __table_args__ = (
        digest_check("digest"),
        sa.ForeignKeyConstraint(
            ("revision_id", "digest"),
            ("draft_revisions.revision_id", "draft_revisions.harbor_digest"),
            name="fk_draft_revision_gate_results_revision_digest",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ("evidence_history_id", "revision_id"),
            ("gate_history.history_id", "gate_history.draft_revision_id"),
            name="fk_draft_revision_gate_results_evidence_history_revision",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ("quality_check_job_id", "revision_id", "digest"),
            (
                "draft_quality_check_runs.job_id",
                "draft_quality_check_runs.revision_id",
                "draft_quality_check_runs.digest",
            ),
            name="fk_draft_revision_gate_results_quality_job_revision",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "NOT quality_check_passed OR quality_check_job_id IS NOT NULL "
            "OR harbor_checks_job_id IS NOT NULL",
            name="quality_pass_requires_job",
        ),
        sa.CheckConstraint("nop_exceptions >= 0", name="nop_exceptions_non_negative"),
        sa.CheckConstraint(
            "oracle_exceptions >= 0", name="oracle_exceptions_non_negative"
        ),
        sa.CheckConstraint(
            "gate_error IS NOT NULL OR gate_error_detail IS NULL",
            name="gate_error_detail_requires_code",
        ),
    )

    revision_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    nop_reward: Mapped[float | None] = mapped_column(sa.Float)
    oracle_reward: Mapped[float | None] = mapped_column(sa.Float)
    canary_present: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    schema_valid: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    quality_check_passed: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    quality_check_notes: Mapped[str | None] = mapped_column(sa.Text)
    quality_check_job_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    #: The Harbor-checks run whose check line wrote `quality_check_passed`.
    harbor_checks_job_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("harbor_check_runs.job_id", ondelete="RESTRICT"),
    )
    nop_exceptions: Mapped[int | None] = mapped_column(sa.Integer)
    oracle_exceptions: Mapped[int | None] = mapped_column(sa.Integer)
    gate_error: Mapped[GateError | None] = mapped_column(
        pg_enum(GateError, "gate_error")
    )
    gate_error_detail: Mapped[str | None] = mapped_column(sa.Text)
    checked_at: Mapped[datetime | None] = mapped_column(Timestamp)
    evidence_history_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    passed: Mapped[bool] = mapped_column(
        sa.Boolean,
        sa.Computed(
            "gate_error IS NULL "
            "AND COALESCE(nop_exceptions, 0) = 0 "
            "AND COALESCE(oracle_exceptions, 0) = 0 "
            "AND COALESCE(nop_reward = 0.0, false) "
            "AND COALESCE(oracle_reward = 1.0, false) "
            "AND schema_valid AND quality_check_passed",
            persisted=True,
        ),
        nullable=False,
    )

    @property
    def outcome(self) -> GateOutcome:
        return gate_outcome(
            checked_at=self.checked_at,
            nop_reward=self.nop_reward,
            oracle_reward=self.oracle_reward,
            nop_exceptions=self.nop_exceptions,
            oracle_exceptions=self.oracle_exceptions,
            gate_error=self.gate_error,
            canary_present=self.canary_present,
            schema_valid=self.schema_valid,
            quality_check_passed=self.quality_check_passed,
        )


class DraftQualityCheckRun(Base):
    """One durable Harbor quality child for an exact oracle run.

    **Two subjects, one table** (ticket 135). It was born draft-only and the
    name is historical: the check rung -- Harbor's `analyze` phase (a),
    `harbor.analyze.checker` -- is the same wrapper task, the same evaluator
    definition, and the same evidence rules whichever bundle it is aimed at, so
    an immutable `Task` records its check here too rather than in a parallel
    table that would have to be kept in step by hand. `num_nonnulls` is what
    keeps a row from claiming both, exactly as `validity_gate_runs` does for
    the nop/oracle rungs.

    Everything that reads this table by `job_id` -- the worker's
    non-Task-resolving carve-out for wrapper trials, `prepare_gate_run`'s
    dispatch, `ingest_trial_result`'s replay guard -- therefore needed no
    change to cover tasks, which is the point of not forking it.
    """

    __tablename__ = "draft_quality_check_runs"
    __table_args__ = (
        digest_check("digest"),
        digest_check("rubric_digest"),
        digest_check("prompt_digest"),
        digest_check("output_digest"),
        digest_check("wrapper_digest"),
        sa.UniqueConstraint("predecessor_oracle_job_id"),
        sa.UniqueConstraint(
            "job_id", "revision_id", "digest", name="uq_draft_quality_job_revision"
        ),
        sa.CheckConstraint(
            "num_nonnulls(task_id, revision_id) = 1",
            name="exactly_one_quality_subject",
        ),
        sa.ForeignKeyConstraint(
            ("revision_id", "digest"),
            ("draft_revisions.revision_id", "draft_revisions.harbor_digest"),
            name="fk_draft_quality_runs_revision_digest",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ("task_id", "digest"),
            ("tasks.task_id", "tasks.digest"),
            # RESTRICT, not CASCADE, and for the same reason `gate_history`
            # restricts: a sealed check run is evidence, and the append-only
            # trigger refuses the DELETE a cascade would issue -- so a cascade
            # here would turn "delete this task" into an opaque trigger error
            # instead of a foreign-key refusal that names the evidence.
            name="fk_draft_quality_runs_task_digest",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ("evidence_history_id", "task_id"),
            ("gate_history.history_id", "gate_history.task_id"),
            name="fk_draft_quality_runs_history_task",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ("trial_id", "job_id"),
            ("trials.trial_id", "trials.job_id"),
            name="fk_draft_quality_runs_trial_job",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ("evidence_history_id", "revision_id"),
            ("gate_history.history_id", "gate_history.draft_revision_id"),
            name="fk_draft_quality_runs_history_revision",
            ondelete="RESTRICT",
        ),
    )

    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
        primary_key=True,
    )
    #: Exactly one of these two is set. A draft revision is the authoring
    #: subject; a task is the immutable one the market runs.
    revision_id: Mapped[UUID | None] = mapped_column(sa.Uuid, nullable=True, index=True)
    task_id: Mapped[UUID | None] = mapped_column(sa.Uuid, nullable=True, index=True)
    digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    predecessor_oracle_job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("validity_gate_runs.job_id", ondelete="RESTRICT"),
        nullable=False,
    )
    harbor_version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    agent: Mapped[str] = mapped_column(sa.Text, nullable=False)
    model: Mapped[str] = mapped_column(sa.Text, nullable=False)
    rubric_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    prompt_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    output_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    wrapper_digest: Mapped[str | None] = mapped_column(sa.Text)
    trial_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    evidence_history_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    result_recorded_at: Mapped[datetime | None] = mapped_column(Timestamp)
