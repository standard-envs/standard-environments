"""Add `transfer_usage_events`, `transfer_ledger_watermarks` and `transfer_charge`
ledger kind (ADR-0048)."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "8d4c1b7e92a3"
down_revision = "0c95837bf213"
branch_labels = None
depends_on = None

_VIEW_ASK_FN = """
CREATE FUNCTION compute_usage_view_ask_transfer_usage_events() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO compute_usage_view_asks (month)
    SELECT DISTINCT to_char(r.occurred_at AT TIME ZONE 'America/Los_Angeles', 'YYYY-MM')
    FROM view_new_rows r;
    RETURN NULL;
END;
$$
""".strip()


def upgrade() -> None:
    """Create transfer books, watermark table, triggers, and `transfer_charge` kind."""
    op.execute("ALTER TYPE ledger_entry_kind ADD VALUE IF NOT EXISTS 'transfer_charge'")
    op.create_table(
        "transfer_usage_events",
        sa.Column(
            "event_id",
            sa.Uuid(),
            primary_key=True,
            server_default=sa.func.gen_random_uuid(),
        ),
        sa.Column("event_key", sa.Text(), nullable=True),
        sa.Column("user_id", sa.Text(), nullable=True),
        sa.Column("organization_id", sa.Text(), nullable=True),
        sa.Column("feature", sa.Text(), nullable=False),
        sa.Column("direction", sa.Text(), nullable=False),
        sa.Column("transfer_kind", sa.Text(), nullable=False),
        sa.Column("subject_kind", sa.Text(), nullable=False),
        sa.Column("subject_id", sa.Text(), nullable=False),
        sa.Column("bytes", sa.BigInteger(), nullable=False),
        sa.Column("region", sa.Text(), nullable=True),
        sa.Column("cost_micros_per_gib", sa.Numeric(), nullable=True),
        sa.Column("charge_micros_per_gib", sa.Numeric(), nullable=True),
        sa.Column("cost_micros", sa.Numeric(), nullable=True),
        sa.Column("charge_micros", sa.Numeric(), nullable=True),
        sa.Column(
            "payer",
            postgresql.ENUM(name="compute_payer", create_type=False),
            nullable=False,
        ),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "event_key", name=op.f("uq_transfer_usage_events_event_key")
        ),
        sa.CheckConstraint(
            "feature IN ('task_pull', 'harness_pull', 'mcp_pull', "
            "'artifact_download', 'vm_transfer', 'task_push', 'trace_push')",
            name=op.f("ck_transfer_usage_events_feature_known"),
        ),
        sa.CheckConstraint(
            "direction IN ('egress', 'ingress', 'nat')",
            name=op.f("ck_transfer_usage_events_direction_known"),
        ),
        sa.CheckConstraint(
            "subject_kind IN ('task', 'harness_version', 'mcp_server', "
            "'trial', 'attempt', 'upload_session')",
            name=op.f("ck_transfer_usage_events_subject_kind_known"),
        ),
        sa.CheckConstraint(
            "bytes >= 0", name=op.f("ck_transfer_usage_events_bytes_non_negative")
        ),
        sa.CheckConstraint(
            "cost_micros_per_gib IS NULL OR cost_micros_per_gib >= 0",
            name=op.f("ck_transfer_usage_events_cost_rate_non_negative"),
        ),
        sa.CheckConstraint(
            "charge_micros_per_gib IS NULL OR charge_micros_per_gib >= 0",
            name=op.f("ck_transfer_usage_events_charge_rate_non_negative"),
        ),
        sa.CheckConstraint(
            "cost_micros IS NULL OR cost_micros >= 0",
            name=op.f("ck_transfer_usage_events_cost_non_negative"),
        ),
        sa.CheckConstraint(
            "charge_micros IS NULL OR charge_micros >= 0",
            name=op.f("ck_transfer_usage_events_charge_non_negative"),
        ),
        sa.CheckConstraint(
            "charge_micros_per_gib IS NULL OR cost_micros_per_gib IS NOT NULL",
            name=op.f("ck_transfer_usage_events_charge_rate_requires_cost"),
        ),
        sa.CheckConstraint(
            "charge_micros IS NULL OR cost_micros IS NOT NULL",
            name=op.f("ck_transfer_usage_events_charge_requires_cost"),
        ),
    )
    op.create_index(
        "ix_transfer_usage_events_org_occurred",
        "transfer_usage_events",
        ["organization_id", "occurred_at"],
    )
    op.create_index(
        "ix_transfer_usage_events_user_occurred",
        "transfer_usage_events",
        ["user_id", "occurred_at"],
    )
    op.create_index(
        "ix_transfer_usage_events_occurred", "transfer_usage_events", ["occurred_at"]
    )
    op.execute(
        "CREATE TRIGGER trg_transfer_usage_events_append_only "
        "BEFORE UPDATE OR DELETE ON transfer_usage_events "
        "FOR EACH ROW EXECUTE FUNCTION compute_usage_append_only();"
    )
    op.execute(_VIEW_ASK_FN)
    op.execute(
        "CREATE TRIGGER compute_usage_view_ask "
        "AFTER INSERT ON transfer_usage_events "
        "REFERENCING NEW TABLE AS view_new_rows FOR EACH STATEMENT "
        "EXECUTE FUNCTION compute_usage_view_ask_transfer_usage_events();"
    )

    op.create_table(
        "transfer_ledger_watermarks",
        sa.Column(
            "organization_id",
            sa.Uuid(),
            sa.ForeignKey("organizations.organization_id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column(
            "unposted_micros", sa.Numeric(), nullable=False, server_default="0"
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "unposted_micros >= 0",
            name=op.f("ck_transfer_ledger_watermarks_unposted_non_negative"),
        ),
    )


def downgrade() -> None:
    """Drop unused transfer tables and triggers; `transfer_charge` label stays."""
    op.execute(
        "LOCK TABLE transfer_usage_events, transfer_ledger_watermarks "
        "IN ACCESS EXCLUSIVE MODE"
    )
    # bounded: three read-only EXISTS probes stopping at the first row.
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM transfer_usage_events)
             OR EXISTS (SELECT 1 FROM transfer_ledger_watermarks)
             OR EXISTS (
               SELECT 1 FROM ledger_entries WHERE kind::text = 'transfer_charge'
             ) THEN
            RAISE EXCEPTION 'cannot discard transfer metering history';
          END IF;
        END $$
        """
    )
    op.drop_table("transfer_ledger_watermarks")
    op.execute(
        "DROP TRIGGER IF EXISTS compute_usage_view_ask ON transfer_usage_events;"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS compute_usage_view_ask_transfer_usage_events();"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_transfer_usage_events_append_only "
        "ON transfer_usage_events;"
    )
    op.drop_table("transfer_usage_events")
