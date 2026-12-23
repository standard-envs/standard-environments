"""Category B -- the compute usage books (okf/architectures/compute-usage-metering.md).

Append-only tables record every attempt that starts platform-paid compute, what its
machine used and what it moved. A trigger refuses every UPDATE and DELETE: a
correction is a new row. What the use costs is a billing build's to map.

References to runs, analyses, Task QA sessions and users are soft (text ids, no
foreign keys), as `ledger_entries.ref_id` is: the books must outlive the rows
they describe, and a deleted benchmark must never cascade into a closed month.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp, created_at, pg_enum
from ge_core.metering.payer import AttemptOutcome, Payer
from ge_core.metering.usage import UsageSource

#: Each of these gets `trg_<table>_append_only` from its migration.
COMPUTE_USAGE_APPEND_ONLY_TABLES = (
    "compute_usage_attempts",
    "compute_usage_starts",
    "compute_usage_closes",
    "compute_usage_measurements",
    "compute_month_closes",
    "transfer_usage_events",
)


def _uuid_pk() -> Mapped[UUID]:
    """A server-generated UUID primary key."""
    return mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )


class ComputeUsageAttempt(Base):
    """One platform-paid compute attempt, written before its machine starts."""

    __tablename__ = "compute_usage_attempts"
    __table_args__ = (
        sa.CheckConstraint("vcpus IS NULL OR vcpus > 0", name="vcpus_positive"),
        sa.CheckConstraint(
            "memory_mib IS NULL OR memory_mib > 0", name="memory_positive"
        ),
        sa.CheckConstraint("gpu_count >= 0", name="gpu_count_non_negative"),
        sa.CheckConstraint(
            "cost_micros_per_second IS NULL OR cost_micros_per_second >= 0",
            name="cost_rate_non_negative",
        ),
        sa.CheckConstraint(
            "charge_micros_per_second IS NULL OR charge_micros_per_second >= 0",
            name="charge_rate_non_negative",
        ),
        sa.CheckConstraint(
            "charge_micros_per_second IS NULL OR cost_micros_per_second IS NOT NULL",
            name="charge_requires_cost",
        ),
        sa.Index("ix_compute_usage_attempts_user_started", "user_id", "started_at"),
        sa.Index(
            "ix_compute_usage_attempts_org_started", "organization_id", "started_at"
        ),
        sa.Index("ix_compute_usage_attempts_subject", "subject_kind", "subject_id"),
        # Covers the historical terminal usage backfill's attempt keys.
        sa.Index(
            "ix_compute_usage_attempts_kind_attempt",
            "subject_kind",
            "attempt_id",
            postgresql_include=["subject_id"],
        ),
    )

    attempt_id: Mapped[UUID] = _uuid_pk()
    #: The provider's own name for this attempt (a Batch job id, or the Cloud Run
    #: launch key), which is what makes a retried write idempotent.
    attempt_key: Mapped[str] = mapped_column(sa.Text, nullable=False, unique=True)
    source: Mapped[UsageSource] = mapped_column(
        pg_enum(UsageSource, "compute_usage_source"), nullable=False
    )
    #: Who started it; NULL for a launch no user asked for, which the platform pays.
    user_id: Mapped[str | None] = mapped_column(sa.Text)
    #: Soft billing organization UUID; NULL for platform-paid launches with no user.
    organization_id: Mapped[str | None] = mapped_column(sa.Text)
    feature: Mapped[str] = mapped_column(sa.Text, nullable=False)
    lane: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: "job", "analysis" or "task_qa_session"; with `subject_id`, a soft reference.
    subject_kind: Mapped[str] = mapped_column(sa.Text, nullable=False)
    subject_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    phase: Mapped[str | None] = mapped_column(sa.Text)
    attempt_number: Mapped[int | None] = mapped_column(sa.Integer)
    machine_type: Mapped[str | None] = mapped_column(sa.Text)
    vcpus: Mapped[Decimal | None] = mapped_column(sa.Numeric)
    memory_mib: Mapped[int | None] = mapped_column(sa.Integer)
    gpu_type: Mapped[str | None] = mapped_column(sa.Text)
    gpu_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default="0"
    )
    boot_disk_gib: Mapped[int | None] = mapped_column(sa.Integer)
    region: Mapped[str | None] = mapped_column(sa.Text)
    provisioning_model: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: Cost and marked-up charge in micro-dollars per second, fixed at launch.
    cost_micros_per_second: Mapped[Decimal | None] = mapped_column(sa.Numeric)
    charge_micros_per_second: Mapped[Decimal | None] = mapped_column(sa.Numeric)
    started_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    #: Facts a backfill had to approximate ("job_level_machine_type", ...).
    approximations: Mapped[list[str]] = mapped_column(
        sa.ARRAY(sa.Text), nullable=False, server_default=sa.text("'{}'")
    )
    recorded_at: Mapped[datetime] = created_at()


class ComputeUsageStart(Base):
    """When one open attempt entered its billable running state (append-only)."""

    __tablename__ = "compute_usage_starts"

    attempt_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("compute_usage_attempts.attempt_id", ondelete="RESTRICT"),
        primary_key=True,
    )
    running_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    recorded_at: Mapped[datetime] = created_at()


class ComputeUsageActive(Base):
    """Currently open attempts maintained by triggers for server-only in-flight reads;
    never replicated to Zero (ADR-0020, ADR-0044)."""

    __tablename__ = "compute_usage_active"
    __table_args__ = (
        sa.CheckConstraint(
            "charge_micros_per_second IS NULL OR charge_micros_per_second >= 0",
            name="charge_rate_non_negative",
        ),
        sa.CheckConstraint(
            "cost_micros_per_second IS NULL OR cost_micros_per_second >= 0",
            name="cost_rate_non_negative",
        ),
        sa.Index("ix_compute_usage_active_org", "organization_id"),
        sa.Index("ix_compute_usage_active_user", "user_id"),
    )

    attempt_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("compute_usage_attempts.attempt_id", ondelete="RESTRICT"),
        primary_key=True,
    )
    organization_id: Mapped[str | None] = mapped_column(sa.Text)
    user_id: Mapped[str | None] = mapped_column(sa.Text)
    feature: Mapped[str] = mapped_column(sa.Text, nullable=False)
    lane: Mapped[str] = mapped_column(sa.Text, nullable=False)
    subject_kind: Mapped[str] = mapped_column(sa.Text, nullable=False)
    subject_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    started_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    running_at: Mapped[datetime | None] = mapped_column(Timestamp)
    charge_micros_per_second: Mapped[Decimal | None] = mapped_column(sa.Numeric)
    cost_micros_per_second: Mapped[Decimal | None] = mapped_column(sa.Numeric)


class ComputeUsageClose(Base):
    """How and when one attempt stopped, and who pays for it."""

    __tablename__ = "compute_usage_closes"
    __table_args__ = (
        sa.CheckConstraint(
            "running_at IS NULL OR running_at <= ended_at", name="running_before_end"
        ),
    )

    attempt_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("compute_usage_attempts.attempt_id", ondelete="RESTRICT"),
        primary_key=True,
    )
    #: When the machine actually ran; NULL for an attempt that never started.
    running_at: Mapped[datetime | None] = mapped_column(Timestamp)
    ended_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    outcome: Mapped[AttemptOutcome] = mapped_column(
        pg_enum(AttemptOutcome, "compute_attempt_outcome"), nullable=False
    )
    reason: Mapped[str | None] = mapped_column(sa.Text)
    payer: Mapped[Payer] = mapped_column(
        pg_enum(Payer, "compute_payer"), nullable=False
    )
    payer_rule_version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The machine the phase actually got, when it differs from the request.
    machine_type: Mapped[str | None] = mapped_column(sa.Text)
    execution_name: Mapped[str | None] = mapped_column(sa.Text)
    approximations: Mapped[list[str]] = mapped_column(
        sa.ARRAY(sa.Text), nullable=False, server_default=sa.text("'{}'")
    )
    recorded_at: Mapped[datetime] = created_at()


class ComputeUsageMeasurement(Base):
    """What one attempt's machine used, as the lane sampled it, written at its close."""

    __tablename__ = "compute_usage_measurements"
    __table_args__ = (
        sa.CheckConstraint("oom_kills >= 0", name="oom_kills_non_negative"),
        sa.CheckConstraint(
            "verifier_timeouts >= 0", name="verifier_timeouts_non_negative"
        ),
        *(
            sa.CheckConstraint(
                f"{name} IS NULL OR {name} >= 0", name=f"{name}_non_negative"
            )
            for name in (
                "cas_read_bytes",
                "registry_pull_bytes",
                "net_rx_bytes",
                "net_tx_bytes",
            )
        ),
        sa.Index("ix_compute_usage_measurements_task", "task_digest", "agent", "model"),
    )

    attempt_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("compute_usage_attempts.attempt_id", ondelete="RESTRICT"),
        primary_key=True,
    )
    #: The job's one task bundle and agent; NULL for a job that ran several.
    task_digest: Mapped[str | None] = mapped_column(sa.Text)
    agent: Mapped[str | None] = mapped_column(sa.Text)
    model: Mapped[str | None] = mapped_column(sa.Text)
    vm_memory_peak_mib: Mapped[int | None] = mapped_column(sa.Integer)
    vm_memory_total_mib: Mapped[int | None] = mapped_column(sa.Integer)
    #: The largest trial's containers, summed per sample, at their highest.
    trial_memory_peak_mib: Mapped[int | None] = mapped_column(sa.Integer)
    trial_cpu_peak_cores: Mapped[Decimal | None] = mapped_column(sa.Numeric)
    oom_kills: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default="0"
    )
    #: False when the VM's `docker events` stream broke, so a kill may be unseen.
    oom_watched: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.true()
    )
    #: Trials whose verifier hit Harbor's timeout.
    verifier_timeouts: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default="0"
    )
    disk_used_gib: Mapped[int | None] = mapped_column(sa.Integer)
    disk_total_gib: Mapped[int | None] = mapped_column(sa.Integer)
    #: The boot disk in use at its highest sample; NULL from a VM that predates it.
    disk_peak_gib: Mapped[int | None] = mapped_column(sa.Integer)
    #: The container limits trials ran under; NULL is the task's declaration.
    limit_cpus: Mapped[int | None] = mapped_column(sa.Integer)
    limit_memory_mib: Mapped[int | None] = mapped_column(sa.Integer)
    cas_read_bytes: Mapped[int | None] = mapped_column(sa.BigInteger)
    registry_pull_bytes: Mapped[int | None] = mapped_column(sa.BigInteger)
    net_rx_bytes: Mapped[int | None] = mapped_column(sa.BigInteger)
    net_tx_bytes: Mapped[int | None] = mapped_column(sa.BigInteger)
    samples: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    interval_seconds: Mapped[Decimal] = mapped_column(sa.Numeric, nullable=False)
    recorded_at: Mapped[datetime] = created_at()


class ComputeMonthClose(Base):
    """One closed month: each line, the invoice and the difference, in micros."""

    __tablename__ = "compute_month_closes"

    close_id: Mapped[UUID] = _uuid_pk()
    invoice_month: Mapped[str] = mapped_column(sa.Text, nullable=False, unique=True)
    closed_by: Mapped[str] = mapped_column(sa.Text, nullable=False)
    user_micros: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    platform_micros: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    always_on_micros: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    unattributed_micros: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    credits_micros: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    #: Restatements of earlier closed months booked here; this invoice lacks them.
    carried_in_micros: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    carried_in_months: Mapped[list[str]] = mapped_column(
        sa.ARRAY(sa.Text), nullable=False, server_default=sa.text("'{}'")
    )
    rounding_residual_micros: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    invoice_micros: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    invoice_credits_micros: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    difference_micros: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    difference_credits_micros: Mapped[int] = mapped_column(
        sa.BigInteger, nullable=False
    )
    latest_usage_date: Mapped[date | None] = mapped_column(sa.Date)
    closed_at: Mapped[datetime] = created_at()


# Derived from the books, not part of them: a build that keeps stored views rewrites
# these rows and deletes the asks. Without one, the asks stay in their tables.


class TransferUsageEvent(Base):
    """Append-only transfer event; its cost and charge are exact micro-dollars, or
    null when nothing priced it (ADR-0048)."""

    __tablename__ = "transfer_usage_events"
    __table_args__ = (
        sa.CheckConstraint(
            "feature IN ('task_pull', 'harness_pull', 'mcp_pull', "
            "'artifact_download', 'vm_transfer', 'task_push', 'trace_push')",
            name="feature_known",
        ),
        sa.CheckConstraint(
            "direction IN ('egress', 'ingress', 'nat')", name="direction_known"
        ),
        sa.CheckConstraint(
            "subject_kind IN ('task', 'harness_version', 'mcp_server', "
            "'trial', 'attempt', 'upload_session')",
            name="subject_kind_known",
        ),
        sa.CheckConstraint("bytes >= 0", name="bytes_non_negative"),
        sa.CheckConstraint(
            "cost_micros_per_gib IS NULL OR cost_micros_per_gib >= 0",
            name="cost_rate_non_negative",
        ),
        sa.CheckConstraint(
            "charge_micros_per_gib IS NULL OR charge_micros_per_gib >= 0",
            name="charge_rate_non_negative",
        ),
        sa.CheckConstraint(
            "cost_micros IS NULL OR cost_micros >= 0", name="cost_non_negative"
        ),
        sa.CheckConstraint(
            "charge_micros IS NULL OR charge_micros >= 0", name="charge_non_negative"
        ),
        sa.CheckConstraint(
            "charge_micros_per_gib IS NULL OR cost_micros_per_gib IS NOT NULL",
            name="charge_rate_requires_cost",
        ),
        sa.CheckConstraint(
            "charge_micros IS NULL OR cost_micros IS NOT NULL",
            name="charge_requires_cost",
        ),
        sa.Index(
            "ix_transfer_usage_events_org_occurred", "organization_id", "occurred_at"
        ),
        sa.Index("ix_transfer_usage_events_user_occurred", "user_id", "occurred_at"),
        sa.Index("ix_transfer_usage_events_occurred", "occurred_at"),
    )

    event_id: Mapped[UUID] = _uuid_pk()
    #: Optional idempotency key per request or attempt transfer leg.
    event_key: Mapped[str | None] = mapped_column(sa.Text, unique=True)
    user_id: Mapped[str | None] = mapped_column(sa.Text)
    organization_id: Mapped[str | None] = mapped_column(sa.Text)
    feature: Mapped[str] = mapped_column(sa.Text, nullable=False)
    direction: Mapped[str] = mapped_column(sa.Text, nullable=False)
    transfer_kind: Mapped[str] = mapped_column(sa.Text, nullable=False)
    subject_kind: Mapped[str] = mapped_column(sa.Text, nullable=False)
    subject_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    bytes: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    region: Mapped[str | None] = mapped_column(sa.Text)
    cost_micros_per_gib: Mapped[Decimal | None] = mapped_column(sa.Numeric)
    charge_micros_per_gib: Mapped[Decimal | None] = mapped_column(sa.Numeric)
    cost_micros: Mapped[Decimal | None] = mapped_column(sa.Numeric)
    charge_micros: Mapped[Decimal | None] = mapped_column(sa.Numeric)
    payer: Mapped[Payer] = mapped_column(
        pg_enum(Payer, "compute_payer"), nullable=False
    )
    occurred_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    recorded_at: Mapped[datetime] = created_at()
