"""Category B -- the compute usage books (okf/architectures/compute-usage-metering.md).

Eight append-only tables record every attempt that starts platform-paid compute,
what its machine used, the bill lines Google exports, and the numbers that tie one
to the other. A trigger refuses every UPDATE and DELETE: a correction is a new row.

References to runs, analyses, Task QA sessions and users are soft (text ids, no
foreign keys), as `ledger_entries.ref_id` is: the books must outlive the rows
they describe, and a deleted benchmark must never cascade into a closed month.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp, created_at, pg_enum
from ge_core.metering.cost_classes import CostClass
from ge_core.metering.payer import AttemptOutcome, Payer
from ge_core.metering.usage import AmountKind, PriceSource, UsageSource

#: Every table here gets `trg_<table>_append_only` from its migration.
COMPUTE_USAGE_APPEND_ONLY_TABLES = (
    "compute_usage_attempts",
    "compute_usage_starts",
    "compute_usage_closes",
    "compute_usage_measurements",
    "compute_usage_amounts",
    "compute_bill_lines",
    "compute_prices",
    "compute_markups",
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
        sa.CheckConstraint(
            "cas_read_bytes IS NULL OR cas_read_bytes >= 0",
            name="cas_read_bytes_non_negative",
        ),
        sa.CheckConstraint(
            "registry_pull_bytes IS NULL OR registry_pull_bytes >= 0",
            name="registry_pull_bytes_non_negative",
        ),
        sa.CheckConstraint(
            "net_rx_bytes IS NULL OR net_rx_bytes >= 0",
            name="net_rx_bytes_non_negative",
        ),
        sa.CheckConstraint(
            "net_tx_bytes IS NULL OR net_tx_bytes >= 0",
            name="net_tx_bytes_non_negative",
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
    #: Exact CAS and AR pull bytes and host NIC deltas; NULL from older VMs.
    cas_read_bytes: Mapped[int | None] = mapped_column(sa.BigInteger)
    registry_pull_bytes: Mapped[int | None] = mapped_column(sa.BigInteger)
    net_rx_bytes: Mapped[int | None] = mapped_column(sa.BigInteger)
    net_tx_bytes: Mapped[int | None] = mapped_column(sa.BigInteger)
    samples: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    interval_seconds: Mapped[Decimal] = mapped_column(sa.Numeric, nullable=False)
    recorded_at: Mapped[datetime] = created_at()


class ComputeBillLine(Base):
    """One billing-export line in micro-dollars, imported or a restatement delta."""

    __tablename__ = "compute_bill_lines"
    __table_args__ = (
        sa.Index("ix_compute_bill_lines_line_key", "line_key"),
        sa.Index("ix_compute_bill_lines_month", "invoice_month", "cost_class"),
        sa.Index("ix_compute_bill_lines_batch_job", "batch_job_id"),
        sa.Index("ix_compute_bill_lines_day", "usage_date", "service"),
    )

    line_id: Mapped[UUID] = _uuid_pk()
    #: Hash of the import key; a restatement appends a delta line with the same key.
    line_key: Mapped[str] = mapped_column(sa.Text, nullable=False)
    usage_date: Mapped[date] = mapped_column(sa.Date, nullable=False)
    invoice_month: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The open month this line is booked into (its own, or the next open one).
    booked_month: Mapped[str] = mapped_column(sa.Text, nullable=False)
    service: Mapped[str] = mapped_column(sa.Text, nullable=False)
    sku: Mapped[str] = mapped_column(sa.Text, nullable=False)
    sku_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    region: Mapped[str | None] = mapped_column(sa.Text)
    resource_name: Mapped[str | None] = mapped_column(sa.Text)
    batch_job_id: Mapped[str | None] = mapped_column(sa.Text)
    ge_job_id: Mapped[str | None] = mapped_column(sa.Text)
    ge_phase: Mapped[str | None] = mapped_column(sa.Text)
    usage_amount: Mapped[Decimal] = mapped_column(sa.Numeric, nullable=False)
    usage_unit: Mapped[str] = mapped_column(sa.Text, nullable=False)
    cost_micros: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    credits_micros: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    cost_class: Mapped[CostClass] = mapped_column(
        pg_enum(CostClass, "compute_cost_class"), nullable=False
    )
    cost_class_row: Mapped[str | None] = mapped_column(sa.Text)
    cost_class_version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    is_restatement: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    #: The newest export time among the rows summed here; the next sync reads after it.
    exported_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    import_run_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    recorded_at: Mapped[datetime] = created_at()


class ComputePrice(Base):
    """One SKU's effective unit price, from the bill export or Catalog API."""

    __tablename__ = "compute_prices"
    __table_args__ = (
        sa.CheckConstraint("unit_price >= 0", name="unit_price_non_negative"),
        sa.Index("ix_compute_prices_sku", "sku", "region", "effective_from"),
        sa.Index(
            "ix_compute_prices_source_sku", "source", "sku", "region", "effective_from"
        ),
    )

    price_id: Mapped[UUID] = _uuid_pk()
    source: Mapped[PriceSource] = mapped_column(
        pg_enum(PriceSource, "compute_price_source"),
        nullable=False,
        server_default=PriceSource.BILL_EXPORT.value,
        default=PriceSource.BILL_EXPORT,
    )
    sku: Mapped[str] = mapped_column(sa.Text, nullable=False)
    sku_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The export line's region; one SKU name can cover several (`Americas`).
    region: Mapped[str | None] = mapped_column(sa.Text)
    unit: Mapped[str] = mapped_column(sa.Text, nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(sa.Numeric, nullable=False)
    effective_from: Mapped[date] = mapped_column(sa.Date, nullable=False)
    recorded_at: Mapped[datetime] = created_at()


class ComputeMarkup(Base):
    """The multiplier shown on cost from a date on (2.0 at launch)."""

    __tablename__ = "compute_markups"
    __table_args__ = (sa.CheckConstraint("multiplier > 0", name="multiplier_positive"),)

    markup_id: Mapped[UUID] = _uuid_pk()
    multiplier: Mapped[Decimal] = mapped_column(sa.Numeric, nullable=False)
    effective_from: Mapped[date] = mapped_column(sa.Date, nullable=False, unique=True)
    recorded_at: Mapped[datetime] = created_at()


class ComputeUsageAmount(Base):
    """One number on one attempt: estimate, billed, allocated or adjustment."""

    __tablename__ = "compute_usage_amounts"
    __table_args__ = (
        sa.CheckConstraint(
            "kind = 'adjustment' OR cents >= 0", name="cents_non_negative"
        ),
        sa.Index("ix_compute_usage_amounts_attempt", "attempt_id", "kind"),
        sa.Index("ix_compute_usage_amounts_month", "booked_month", "account"),
        sa.Index(
            "ix_compute_usage_amounts_allocation_day",
            "allocation_service",
            "allocation_date",
            postgresql_where=sa.text("kind = 'allocated'"),
        ),
        sa.Index(
            "uq_compute_usage_amounts_estimate",
            "attempt_id",
            unique=True,
            postgresql_where=sa.text("kind = 'estimate'"),
        ),
        sa.Index(
            "uq_compute_usage_amounts_billed",
            "attempt_id",
            "bill_line_id",
            unique=True,
            postgresql_where=sa.text("kind IN ('billed', 'adjustment')"),
        ),
    )

    amount_id: Mapped[UUID] = _uuid_pk()
    attempt_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("compute_usage_attempts.attempt_id", ondelete="RESTRICT"),
        nullable=False,
    )
    kind: Mapped[AmountKind] = mapped_column(
        pg_enum(AmountKind, "compute_amount_kind"), nullable=False
    )
    #: `organization:<id>` (or `user:<id>`) / `platform:compute`, matching ledger.
    account: Mapped[str] = mapped_column(sa.Text, nullable=False)
    cents: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    booked_month: Mapped[str] = mapped_column(sa.Text, nullable=False)
    bill_line_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("compute_bill_lines.line_id", ondelete="RESTRICT")
    )
    #: The attempt's share of its bill line or day's pool.
    split_ratio: Mapped[Decimal | None] = mapped_column(sa.Numeric)
    allocation_run_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    allocation_service: Mapped[str | None] = mapped_column(sa.Text)
    allocation_date: Mapped[date | None] = mapped_column(sa.Date)
    #: An allocated share's part (`pricing.part_of`); a billed row reads its line's.
    part: Mapped[str | None] = mapped_column(sa.Text)
    price_ids: Mapped[list[UUID] | None] = mapped_column(sa.ARRAY(sa.Uuid))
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


# Derived from the books, not part of them: the worker rewrites these rows whenever a
# books insert asks (`services/compute_usage_stored.py`).


class ComputeUsageAttemptNumbers(Base):
    """One attempt's estimate, billed and allocated cents and its parts, rewritten from
    its amounts whenever an amount touching it is added."""

    __tablename__ = "compute_usage_attempt_numbers"

    attempt_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("compute_usage_attempts.attempt_id", ondelete="RESTRICT"),
        primary_key=True,
    )
    estimate_cents: Mapped[int | None] = mapped_column(sa.BigInteger)
    billed_cents: Mapped[int | None] = mapped_column(sa.BigInteger)
    allocated_cents: Mapped[int | None] = mapped_column(sa.BigInteger)
    #: `{part: [billed, allocated]}`, each null when that part has no such amount.
    parts: Mapped[dict[str, list[int | None]]] = mapped_column(JSONB, nullable=False)
    #: The calculation that wrote this row; a reader recalculates a row of another.
    version: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    computed_at: Mapped[datetime] = mapped_column(
        Timestamp, nullable=False, server_default=sa.func.now()
    )


class ComputeUsageNumberAsk(Base):
    """A request to rewrite one attempt's numbers, appended in the writing commit."""

    __tablename__ = "compute_usage_number_asks"

    ask_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(always=True), primary_key=True
    )
    attempt_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False, index=True)


class ComputeUsageDayAsk(Base):
    """A new allocation run's (service, day): the worker rewrites every attempt any run
    of that day gave a share to."""

    __tablename__ = "compute_usage_day_asks"

    ask_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(always=True), primary_key=True
    )
    allocation_service: Mapped[str] = mapped_column(sa.Text, nullable=False)
    allocation_date: Mapped[date] = mapped_column(sa.Date, nullable=False)


class ComputeUsageMonthLines(Base):
    """One month's lines and Cloud Run pools, rewritten when a bill line or an
    allocation lands in it."""

    __tablename__ = "compute_usage_month_lines"

    month: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    lines: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    #: The newest usage day booked into the month; the month list reads it.
    latest_usage_date: Mapped[date | None] = mapped_column(sa.Date)
    version: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    computed_at: Mapped[datetime] = mapped_column(
        Timestamp, nullable=False, server_default=sa.func.now()
    )


class ComputeUsageMonthAsk(Base):
    """A request to rewrite one month's lines, appended in the writing commit."""

    __tablename__ = "compute_usage_month_asks"

    ask_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(always=True), primary_key=True
    )
    month: Mapped[str] = mapped_column(sa.Text, nullable=False, index=True)
    owner_key: Mapped[str] = mapped_column(
        sa.Text, nullable=False, server_default=sa.text("'audience:owner'")
    )


class ComputeUsageMonthView(Base):
    """The owner's stored month aggregates, before applying the current markup."""

    __tablename__ = "compute_usage_month_views"

    month: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    listed: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    document: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    version: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    owner_key: Mapped[str] = mapped_column(sa.Text, nullable=False)
    computed_at: Mapped[datetime] = created_at()


class ComputeUsageViewAsk(Base):
    """An append-only request to rebuild one month, or all months when null."""

    __tablename__ = "compute_usage_view_asks"

    ask_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(always=True), primary_key=True
    )
    month: Mapped[str | None] = mapped_column(sa.Text)
    owner_key: Mapped[str] = mapped_column(
        sa.Text, nullable=False, server_default=sa.text("'audience:owner'")
    )


class ComputeUsageViewState(Base):
    """The owner's month index and whether its initial backfill has completed."""

    __tablename__ = "compute_usage_view_state"

    id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    ready: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    month_index: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")
    )
    owner_key: Mapped[str] = mapped_column(sa.Text, nullable=False)


class ComputeUsageMarkupView(Base):
    """A markup row exposed only to the owner, including future effective dates."""

    __tablename__ = "compute_usage_markup_views"

    markup_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    multiplier: Mapped[str] = mapped_column(sa.Text, nullable=False)
    effective_from: Mapped[str] = mapped_column(sa.Text, nullable=False)
    owner_key: Mapped[str] = mapped_column(sa.Text, nullable=False)


class ComputeUsageAttemptView(Base):
    """One owner-visible attempt row for drill-down reads before markup."""

    __tablename__ = "compute_usage_attempt_views"
    __table_args__ = (
        sa.Index(
            "ix_compute_usage_attempt_views_month_user",
            "month",
            "user_id",
            "started_at_key",
            "attempt_key",
        ),
        sa.Index(
            "ix_compute_usage_attempt_views_month_user_feature",
            "month",
            "user_id",
            "feature",
            "started_at_key",
            "attempt_key",
        ),
        sa.Index(
            "ix_compute_usage_attempt_views_month_user_billed",
            "month",
            "user_id",
            sa.text("has_billed DESC"),
            sa.text("billed_cents DESC"),
            sa.text("started_at_key DESC"),
            "attempt_key",
            "attempt_id",
            "organization_id",
            "feature",
            "owner_key",
        ),
        sa.Index(
            "ix_compute_usage_attempt_views_month_user_estimate",
            "month",
            "user_id",
            sa.text("has_estimate DESC"),
            sa.text("estimate_cents DESC"),
            sa.text("started_at_key DESC"),
            "attempt_key",
            "attempt_id",
            "organization_id",
            "feature",
            "owner_key",
        ),
        sa.Index(
            "ix_compute_usage_attempt_views_month_user_outcome",
            "month",
            "user_id",
            sa.text("outcome DESC"),
            sa.text("started_at_key DESC"),
            "attempt_key",
            "attempt_id",
            "organization_id",
            "feature",
            "owner_key",
        ),
    )

    attempt_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    month: Mapped[str] = mapped_column(sa.Text, nullable=False)
    user_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The attempt's organization or `platform`; NULL on a row not yet rewritten.
    organization_id: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    feature: Mapped[str] = mapped_column(sa.Text, nullable=False)
    started_at_key: Mapped[str] = mapped_column(sa.Text, nullable=False)
    attempt_key: Mapped[str] = mapped_column(sa.Text, nullable=False)
    has_estimate: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    estimate_cents: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    has_billed: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    billed_cents: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    outcome: Mapped[str] = mapped_column(sa.Text, nullable=False)
    document: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    version: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    owner_key: Mapped[str] = mapped_column(sa.Text, nullable=False)
    computed_at: Mapped[datetime] = created_at()


class ComputeChargeTotal(Base):
    """What one account is charged in a month, by organization and kind of work. Zero
    sends accounts these rows whole, so no column may hold or hint at our cost."""

    __tablename__ = "compute_charge_totals"
    __table_args__ = (
        sa.Index("ix_compute_charge_totals_user", "user_id"),
        sa.Index("ix_compute_charge_totals_organization", "organization_id"),
    )

    month: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    #: The organization's id, or `platform` for attempts that have none.
    organization_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    feature: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    charge_cents: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    runs: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    running: Mapped[int] = mapped_column(sa.Integer, nullable=False)


class ComputeCharge(Base):
    """What one run is charged in a month, its attempts added together. Zero sends
    accounts these rows whole, so no column may hold or hint at our cost."""

    __tablename__ = "compute_charges"
    __table_args__ = (
        sa.Index("ix_compute_charges_user", "user_id", "month", "launched_at"),
        sa.Index(
            "ix_compute_charges_organization",
            "organization_id",
            "month",
            "launched_at",
        ),
    )

    month: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    organization_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    feature: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    #: The attempt's soft reference: "job", "analysis" or "task_qa_session", and its id.
    subject_kind: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    subject_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    launched_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    charge_cents: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    #: "running", "charged" or "not_charged".
    state: Mapped[str] = mapped_column(sa.Text, nullable=False)


class ComputeSpendAlert(Base):
    """The first alertable charge for an organization, month and threshold."""

    __tablename__ = "compute_spend_alerts"

    month: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    organization_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    threshold_cents: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True)
    charged_cents: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)


class TransferUsageEvent(Base):
    """Append-only transfer event with exact micro-dollar cost and charge (ADR-0048)."""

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


class TransferLedgerWatermark(Base):
    """Sub-cent unposted transfer micro-dollars per enrolled organization (ADR-0048)."""

    __tablename__ = "transfer_ledger_watermarks"
    __table_args__ = (
        sa.CheckConstraint("unposted_micros >= 0", name="unposted_non_negative"),
    )

    organization_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("organizations.organization_id", ondelete="RESTRICT"),
        primary_key=True,
    )
    unposted_micros: Mapped[Decimal] = mapped_column(
        sa.Numeric, nullable=False, server_default="0"
    )
    updated_at: Mapped[datetime] = mapped_column(
        Timestamp, nullable=False, server_default=sa.func.now()
    )
