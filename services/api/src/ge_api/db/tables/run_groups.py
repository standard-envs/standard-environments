"""Normalized durable run-group intent and child-job membership (Ticket 154)."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at, digest_check
from ge_api.db.job_env_sql import render_exact_selector_check


class RunGroup(Base):
    """One immutable benchmark selection and launch intent."""

    __tablename__ = "run_groups"
    __table_args__ = (
        sa.UniqueConstraint("submitted_by", "idempotency_key"),
        sa.UniqueConstraint("group_id", "n_attempts"),
        digest_check("dataset_manifest_digest"),
        digest_check("task_set_digest"),
        digest_check("request_digest"),
        sa.CheckConstraint("length(btrim(idempotency_key)) > 0", name="key_nonempty"),
        sa.CheckConstraint("n_attempts >= 1", name="attempts_positive"),
        sa.CheckConstraint("selected_task_count >= 1", name="tasks_positive"),
        sa.CheckConstraint(
            "total_task_count IS NULL OR total_task_count >= selected_task_count",
            name="total_covers_selected",
        ),
        sa.CheckConstraint("target_count >= 1", name="targets_positive"),
        sa.CheckConstraint("planned_trial_count >= 1", name="trials_positive"),
        sa.CheckConstraint(
            "planned_trial_count = selected_task_count * target_count * n_attempts",
            name="planned_trials_exact",
        ),
        sa.CheckConstraint(
            "gateway IS NULL OR gateway = 'litellm'", name="gateway_supported"
        ),
    )

    group_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    dataset_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    dataset_manifest_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    submitted_by: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False
    )
    idempotency_key: Mapped[str] = mapped_column(sa.Text, nullable=False)
    request_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    task_set_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    n_attempts: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    selected_task_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    total_task_count: Mapped[int | None] = mapped_column(sa.Integer)
    target_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    planned_trial_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    gateway: Mapped[str | None] = mapped_column(sa.Text)
    agent_credential_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    judge_credential_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    environment: Mapped[str] = mapped_column(sa.Text, nullable=False)
    sandbox_project_id: Mapped[str | None] = mapped_column(sa.Text)
    sandbox_region: Mapped[str | None] = mapped_column(sa.Text)
    sandbox_machine_type: Mapped[str | None] = mapped_column(sa.Text)
    sandbox_provisioning_model: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = created_at()


class RunGroupTask(Base):
    """One ordered, digest-pinned task selected into a group."""

    __tablename__ = "run_group_tasks"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("task_id", "task_digest"),
            ("tasks.task_id", "tasks.digest"),
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("group_id", "task_id"),
        digest_check("task_digest"),
        digest_check("archive_digest"),
        sa.CheckConstraint("ordinal >= 0", name="ordinal_nonnegative"),
    )

    group_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("run_groups.group_id", ondelete="CASCADE"),
        primary_key=True,
    )
    ordinal: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    task_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    task_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    archive_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)


class RunGroupTarget(Base):
    """One normalized harness/model entry shared by every child job."""

    __tablename__ = "run_group_targets"
    __table_args__ = (
        sa.CheckConstraint("ordinal >= 0", name="ordinal_nonnegative"),
        sa.CheckConstraint("length(btrim(harness)) > 0", name="harness_nonempty"),
    )

    group_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("run_groups.group_id", ondelete="CASCADE"),
        primary_key=True,
    )
    ordinal: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    harness: Mapped[str] = mapped_column(sa.Text, nullable=False)
    model_name: Mapped[str | None] = mapped_column(sa.Text)


class RunGroupEnv(Base):
    """One reviewed environment selector frozen for a group."""

    __tablename__ = "run_group_env"
    __table_args__ = (
        sa.CheckConstraint(render_exact_selector_check(), name="exact_selector"),
    )

    group_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("run_groups.group_id", ondelete="CASCADE"),
        primary_key=True,
    )
    name: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    value: Mapped[str] = mapped_column(sa.Text, nullable=False)


class RunGroupJob(Base):
    """One child job bound to exactly one selected group task."""

    __tablename__ = "run_group_jobs"
    __table_args__ = (
        sa.UniqueConstraint("group_id", "task_id"),
        sa.UniqueConstraint("group_id", "task_id", "job_id"),
        sa.ForeignKeyConstraint(
            ("group_id", "task_id"),
            ("run_group_tasks.group_id", "run_group_tasks.task_id"),
            ondelete="CASCADE",
        ),
    )

    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
        primary_key=True,
    )
    group_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    task_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)


class RunGroupSampleOrdinal(Base):
    """One admitted sample ordinal under a group's frozen attempt policy."""

    __tablename__ = "run_group_sample_ordinals"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("group_id", "n_attempts"),
            ("run_groups.group_id", "run_groups.n_attempts"),
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("sample_ordinal >= 0", name="ordinal_nonnegative"),
        sa.CheckConstraint(
            "sample_ordinal < n_attempts", name="ordinal_below_attempt_count"
        ),
    )

    group_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    sample_ordinal: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    n_attempts: Mapped[int] = mapped_column(sa.Integer, nullable=False)


class RunGroupAttemptSlot(Base):
    """One immutable logical sample coordinate within a run group."""

    __tablename__ = "run_group_attempt_slots"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("group_id", "task_id"),
            ("run_group_tasks.group_id", "run_group_tasks.task_id"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ("group_id", "target_ordinal"),
            ("run_group_targets.group_id", "run_group_targets.ordinal"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ("group_id", "sample_ordinal"),
            (
                "run_group_sample_ordinals.group_id",
                "run_group_sample_ordinals.sample_ordinal",
            ),
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("group_id", "task_id", "target_ordinal", "sample_ordinal"),
        sa.UniqueConstraint("slot_id", "group_id", "task_id"),
        sa.CheckConstraint("target_ordinal >= 0", name="target_ordinal_nonnegative"),
        sa.CheckConstraint("sample_ordinal >= 0", name="sample_ordinal_nonnegative"),
    )

    slot_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    group_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False, index=True)
    task_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    target_ordinal: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    sample_ordinal: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    created_at: Mapped[datetime] = created_at()


class RunGroupAttemptInitialJob(Base):
    """The exact initial child job whose batch covers one logical slot."""

    __tablename__ = "run_group_attempt_initial_jobs"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("slot_id", "group_id", "task_id"),
            (
                "run_group_attempt_slots.slot_id",
                "run_group_attempt_slots.group_id",
                "run_group_attempt_slots.task_id",
            ),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ("group_id", "task_id", "job_id"),
            (
                "run_group_jobs.group_id",
                "run_group_jobs.task_id",
                "run_group_jobs.job_id",
            ),
            ondelete="CASCADE",
        ),
    )

    slot_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    group_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    task_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    job_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False, index=True)
    created_at: Mapped[datetime] = created_at()
