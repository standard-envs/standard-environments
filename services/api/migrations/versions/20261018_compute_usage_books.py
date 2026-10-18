"""Compute usage books: attempts, closes, amounts, bill lines, prices and closes."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "e689f6cb0dec"
down_revision = "e3a9c51f7b20"
branch_labels = None
depends_on = None

#: Labels are written out, not imported: a migration records what it did that day.
ENUMS = {
    "compute_usage_source": ("live", "backfill"),
    "compute_attempt_outcome": (
        "completed",
        "failed",
        "cancelled",
        "preempted",
        "never_started",
    ),
    "compute_payer": ("user", "platform"),
    "compute_cost_class": ("run_compute", "platform", "always_on", "unattributed"),
    "compute_amount_kind": ("estimate", "billed", "allocated", "adjustment"),
}

APPEND_ONLY_TABLES = (
    "compute_usage_attempts",
    "compute_usage_closes",
    "compute_usage_amounts",
    "compute_bill_lines",
    "compute_prices",
    "compute_markups",
    "compute_month_closes",
)


def _enum(name: str) -> postgresql.ENUM:
    """A reference to an enum type this migration creates."""
    return postgresql.ENUM(*ENUMS[name], name=name, create_type=False)


def _uuid_pk(name: str) -> sa.Column:
    """A server-generated UUID primary key column."""
    return sa.Column(
        name, sa.Uuid(), primary_key=True, server_default=sa.func.gen_random_uuid()
    )


def _recorded_at(name: str = "recorded_at") -> sa.Column:
    """A server-side creation timestamp column."""
    return sa.Column(
        name, sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )


def _text_array(name: str) -> sa.Column:
    """A non-null text array defaulting to empty."""
    return sa.Column(
        name, sa.ARRAY(sa.Text()), nullable=False, server_default=sa.text("'{}'")
    )


def upgrade() -> None:
    """Create the append-only usage books and drop the never-written compute_seconds."""
    bind = op.get_bind()
    for name, labels in ENUMS.items():
        postgresql.ENUM(*labels, name=name).create(bind, checkfirst=False)

    op.create_table(
        "compute_usage_attempts",
        _uuid_pk("attempt_id"),
        sa.Column("attempt_key", sa.Text(), nullable=False),
        sa.Column("source", _enum("compute_usage_source"), nullable=False),
        sa.Column("user_id", sa.Text()),
        sa.Column("feature", sa.Text(), nullable=False),
        sa.Column("lane", sa.Text(), nullable=False),
        sa.Column("subject_kind", sa.Text(), nullable=False),
        sa.Column("subject_id", sa.Text(), nullable=False),
        sa.Column("phase", sa.Text()),
        sa.Column("attempt_number", sa.Integer()),
        sa.Column("machine_type", sa.Text()),
        sa.Column("vcpus", sa.Numeric()),
        sa.Column("memory_mib", sa.Integer()),
        sa.Column("gpu_type", sa.Text()),
        sa.Column("gpu_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("boot_disk_gib", sa.Integer()),
        sa.Column("region", sa.Text()),
        sa.Column("provisioning_model", sa.Text(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        _text_array("approximations"),
        _recorded_at(),
        sa.UniqueConstraint(
            "attempt_key", name=op.f("uq_compute_usage_attempts_attempt_key")
        ),
        sa.CheckConstraint(
            "vcpus IS NULL OR vcpus > 0",
            name=op.f("ck_compute_usage_attempts_vcpus_positive"),
        ),
        sa.CheckConstraint(
            "memory_mib IS NULL OR memory_mib > 0",
            name=op.f("ck_compute_usage_attempts_memory_positive"),
        ),
        sa.CheckConstraint(
            "gpu_count >= 0",
            name=op.f("ck_compute_usage_attempts_gpu_count_non_negative"),
        ),
    )
    op.create_index(
        "ix_compute_usage_attempts_user_started",
        "compute_usage_attempts",
        ["user_id", "started_at"],
    )
    op.create_index(
        "ix_compute_usage_attempts_subject",
        "compute_usage_attempts",
        ["subject_kind", "subject_id"],
    )

    op.create_table(
        "compute_usage_closes",
        sa.Column(
            "attempt_id",
            sa.Uuid(),
            sa.ForeignKey(
                "compute_usage_attempts.attempt_id",
                ondelete="RESTRICT",
                name=op.f("fk_compute_usage_closes_attempt_id"),
            ),
            primary_key=True,
        ),
        sa.Column("running_at", sa.DateTime(timezone=True)),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("outcome", _enum("compute_attempt_outcome"), nullable=False),
        sa.Column("reason", sa.Text()),
        sa.Column("payer", _enum("compute_payer"), nullable=False),
        sa.Column("payer_rule_version", sa.Text(), nullable=False),
        sa.Column("machine_type", sa.Text()),
        sa.Column("execution_name", sa.Text()),
        _text_array("approximations"),
        _recorded_at(),
        sa.CheckConstraint(
            "running_at IS NULL OR running_at <= ended_at",
            name=op.f("ck_compute_usage_closes_running_before_end"),
        ),
    )

    op.create_table(
        "compute_bill_lines",
        _uuid_pk("line_id"),
        sa.Column("line_key", sa.Text(), nullable=False),
        sa.Column("usage_date", sa.Date(), nullable=False),
        sa.Column("invoice_month", sa.Text(), nullable=False),
        sa.Column("booked_month", sa.Text(), nullable=False),
        sa.Column("service", sa.Text(), nullable=False),
        sa.Column("sku", sa.Text(), nullable=False),
        sa.Column("sku_id", sa.Text(), nullable=False),
        sa.Column("region", sa.Text()),
        sa.Column("resource_name", sa.Text()),
        sa.Column("batch_job_id", sa.Text()),
        sa.Column("ge_job_id", sa.Text()),
        sa.Column("ge_phase", sa.Text()),
        sa.Column("usage_amount", sa.Numeric(), nullable=False),
        sa.Column("usage_unit", sa.Text(), nullable=False),
        sa.Column("cost_micros", sa.BigInteger(), nullable=False),
        sa.Column("credits_micros", sa.BigInteger(), nullable=False),
        sa.Column("cost_class", _enum("compute_cost_class"), nullable=False),
        sa.Column("cost_class_row", sa.Text()),
        sa.Column("cost_class_version", sa.Text(), nullable=False),
        sa.Column(
            "is_restatement", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column("exported_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("import_run_id", sa.Uuid(), nullable=False),
        _recorded_at(),
    )
    op.create_index(
        "ix_compute_bill_lines_line_key", "compute_bill_lines", ["line_key"]
    )
    op.create_index(
        "ix_compute_bill_lines_month",
        "compute_bill_lines",
        ["invoice_month", "cost_class"],
    )
    op.create_index(
        "ix_compute_bill_lines_batch_job", "compute_bill_lines", ["batch_job_id"]
    )
    op.create_index(
        "ix_compute_bill_lines_day", "compute_bill_lines", ["usage_date", "service"]
    )

    op.create_table(
        "compute_prices",
        _uuid_pk("price_id"),
        sa.Column("sku", sa.Text(), nullable=False),
        sa.Column("sku_id", sa.Text(), nullable=False),
        sa.Column("region", sa.Text()),
        sa.Column("unit", sa.Text(), nullable=False),
        sa.Column("unit_price", sa.Numeric(), nullable=False),
        sa.Column("effective_from", sa.Date(), nullable=False),
        _recorded_at(),
        sa.CheckConstraint(
            "unit_price >= 0", name=op.f("ck_compute_prices_unit_price_non_negative")
        ),
    )
    op.create_index(
        "ix_compute_prices_sku", "compute_prices", ["sku", "region", "effective_from"]
    )

    op.create_table(
        "compute_markups",
        _uuid_pk("markup_id"),
        sa.Column("multiplier", sa.Numeric(), nullable=False),
        sa.Column("effective_from", sa.Date(), nullable=False),
        _recorded_at(),
        sa.UniqueConstraint(
            "effective_from", name=op.f("uq_compute_markups_effective_from")
        ),
        sa.CheckConstraint(
            "multiplier > 0", name=op.f("ck_compute_markups_multiplier_positive")
        ),
    )

    op.create_table(
        "compute_usage_amounts",
        _uuid_pk("amount_id"),
        sa.Column(
            "attempt_id",
            sa.Uuid(),
            sa.ForeignKey(
                "compute_usage_attempts.attempt_id",
                ondelete="RESTRICT",
                name=op.f("fk_compute_usage_amounts_attempt_id"),
            ),
            nullable=False,
        ),
        sa.Column("kind", _enum("compute_amount_kind"), nullable=False),
        sa.Column("account", sa.Text(), nullable=False),
        sa.Column("cents", sa.BigInteger(), nullable=False),
        sa.Column("booked_month", sa.Text(), nullable=False),
        sa.Column(
            "bill_line_id",
            sa.Uuid(),
            sa.ForeignKey(
                "compute_bill_lines.line_id",
                ondelete="RESTRICT",
                name=op.f("fk_compute_usage_amounts_bill_line_id"),
            ),
        ),
        sa.Column("split_ratio", sa.Numeric()),
        sa.Column("allocation_run_id", sa.Uuid()),
        sa.Column("allocation_service", sa.Text()),
        sa.Column("allocation_date", sa.Date()),
        sa.Column("price_ids", sa.ARRAY(sa.Uuid())),
        _recorded_at(),
        sa.CheckConstraint(
            "kind = 'adjustment' OR cents >= 0",
            name=op.f("ck_compute_usage_amounts_cents_non_negative"),
        ),
    )
    op.create_index(
        "ix_compute_usage_amounts_attempt",
        "compute_usage_amounts",
        ["attempt_id", "kind"],
    )
    op.create_index(
        "ix_compute_usage_amounts_month",
        "compute_usage_amounts",
        ["booked_month", "account"],
    )
    op.create_index(
        "uq_compute_usage_amounts_estimate",
        "compute_usage_amounts",
        ["attempt_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'estimate'"),
    )
    op.create_index(
        "uq_compute_usage_amounts_billed",
        "compute_usage_amounts",
        ["attempt_id", "bill_line_id"],
        unique=True,
        postgresql_where=sa.text("kind IN ('billed', 'adjustment')"),
    )

    op.create_table(
        "compute_month_closes",
        _uuid_pk("close_id"),
        sa.Column("invoice_month", sa.Text(), nullable=False),
        sa.Column("closed_by", sa.Text(), nullable=False),
        *(
            sa.Column(name, sa.BigInteger(), nullable=False)
            for name in (
                "user_micros",
                "platform_micros",
                "always_on_micros",
                "unattributed_micros",
                "credits_micros",
                "carried_in_micros",
            )
        ),
        _text_array("carried_in_months"),
        *(
            sa.Column(name, sa.BigInteger(), nullable=False)
            for name in (
                "rounding_residual_micros",
                "invoice_micros",
                "invoice_credits_micros",
                "difference_micros",
                "difference_credits_micros",
            )
        ),
        sa.Column("latest_usage_date", sa.Date()),
        _recorded_at("closed_at"),
        sa.UniqueConstraint(
            "invoice_month", name=op.f("uq_compute_month_closes_invoice_month")
        ),
    )

    op.execute(
        """
        CREATE FUNCTION compute_usage_append_only() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION '% is append-only: % is not permitted', TG_TABLE_NAME, TG_OP
                USING ERRCODE = 'integrity_constraint_violation';
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    for table in APPEND_ONLY_TABLES:
        op.execute(
            f"CREATE TRIGGER trg_{table}_append_only "
            f"BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION compute_usage_append_only();"
        )

    # The brainstorm's starting markup: twice Google's cost, from the first billed day.
    op.execute(
        "INSERT INTO compute_markups (multiplier, effective_from) "
        "VALUES (2.0, DATE '2026-08-01')"
    )

    op.drop_constraint(
        "ck_cost_attribution_compute_seconds_non_negative", "cost_attribution"
    )
    op.drop_column("cost_attribution", "compute_seconds")


def downgrade() -> None:
    """Drop the usage books and restore the empty compute_seconds column."""
    op.add_column(
        "cost_attribution", sa.Column("compute_seconds", sa.Float(), nullable=True)
    )
    op.create_check_constraint(
        op.f("ck_cost_attribution_compute_seconds_non_negative"),
        "cost_attribution",
        "compute_seconds IS NULL OR compute_seconds >= 0",
    )
    for table in reversed(APPEND_ONLY_TABLES):
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_append_only ON {table};")
    op.execute("DROP FUNCTION IF EXISTS compute_usage_append_only();")
    for table in (
        "compute_month_closes",
        "compute_usage_amounts",
        "compute_markups",
        "compute_prices",
        "compute_bill_lines",
        "compute_usage_closes",
        "compute_usage_attempts",
    ):
        op.drop_table(table)
    bind = op.get_bind()
    for name in reversed(ENUMS):
        postgresql.ENUM(name=name).drop(bind, checkfirst=False)
