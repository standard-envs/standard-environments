"""Add append-only `compute_usage_starts` and trigger-maintained
`compute_usage_active`."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "f3a8c6d21e94"
down_revision = "4ae6095e95ee"
branch_labels = None
depends_on = None

_SYNC_ATTEMPT_FN = """
CREATE FUNCTION sync_compute_usage_active_on_attempt() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO compute_usage_active (
        attempt_id,
        organization_id,
        user_id,
        feature,
        lane,
        subject_kind,
        subject_id,
        started_at,
        running_at,
        charge_micros_per_second,
        cost_micros_per_second
    ) VALUES (
        NEW.attempt_id,
        NEW.organization_id,
        NEW.user_id,
        NEW.feature,
        NEW.lane,
        NEW.subject_kind,
        NEW.subject_id,
        NEW.started_at,
        NULL,
        NEW.charge_micros_per_second,
        NEW.cost_micros_per_second
    )
    ON CONFLICT (attempt_id) DO NOTHING;
    RETURN NULL;
END;
$$
""".strip()

_SYNC_START_FN = """
CREATE FUNCTION sync_compute_usage_active_on_start() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    UPDATE compute_usage_active
    SET running_at = NEW.running_at
    WHERE attempt_id = NEW.attempt_id AND running_at IS NULL;
    RETURN NULL;
END;
$$
""".strip()

_SYNC_CLOSE_FN = """
CREATE FUNCTION sync_compute_usage_active_on_close() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM compute_usage_active WHERE attempt_id = NEW.attempt_id;
    RETURN NULL;
END;
$$
""".strip()

_BACKFILL_ACTIVE_SQL = """
INSERT INTO compute_usage_active (
    attempt_id,
    organization_id,
    user_id,
    feature,
    lane,
    subject_kind,
    subject_id,
    started_at,
    running_at,
    charge_micros_per_second,
    cost_micros_per_second
)
SELECT
    a.attempt_id,
    a.organization_id,
    a.user_id,
    a.feature,
    a.lane,
    a.subject_kind,
    a.subject_id,
    a.started_at,
    s.running_at,
    a.charge_micros_per_second,
    a.cost_micros_per_second
FROM compute_usage_attempts a
LEFT JOIN compute_usage_starts s ON s.attempt_id = a.attempt_id
WHERE NOT EXISTS (
    SELECT 1 FROM compute_usage_closes c WHERE c.attempt_id = a.attempt_id
)
AND NOT EXISTS (
    SELECT 1 FROM compute_usage_active act WHERE act.attempt_id = a.attempt_id
)
ON CONFLICT (attempt_id) DO NOTHING
""".strip()


def upgrade() -> None:
    """Create start/active tables, install triggers, and backfill open attempts."""
    op.create_table(
        "compute_usage_starts",
        sa.Column(
            "attempt_id",
            sa.Uuid(),
            sa.ForeignKey("compute_usage_attempts.attempt_id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column("running_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.execute(
        "CREATE TRIGGER trg_compute_usage_starts_append_only "
        "BEFORE UPDATE OR DELETE ON compute_usage_starts "
        "FOR EACH ROW EXECUTE FUNCTION compute_usage_append_only();"
    )

    op.create_table(
        "compute_usage_active",
        sa.Column(
            "attempt_id",
            sa.Uuid(),
            sa.ForeignKey("compute_usage_attempts.attempt_id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column("organization_id", sa.Text(), nullable=True),
        sa.Column("user_id", sa.Text(), nullable=True),
        sa.Column("feature", sa.Text(), nullable=False),
        sa.Column("lane", sa.Text(), nullable=False),
        sa.Column("subject_kind", sa.Text(), nullable=False),
        sa.Column("subject_id", sa.Text(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("running_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("charge_micros_per_second", sa.Numeric(), nullable=True),
        sa.Column("cost_micros_per_second", sa.Numeric(), nullable=True),
        sa.CheckConstraint(
            "charge_micros_per_second IS NULL OR charge_micros_per_second >= 0",
            name="ck_compute_usage_active_charge_rate_non_negative",
        ),
        sa.CheckConstraint(
            "cost_micros_per_second IS NULL OR cost_micros_per_second >= 0",
            name="ck_compute_usage_active_cost_rate_non_negative",
        ),
    )
    op.create_index(
        "ix_compute_usage_active_org", "compute_usage_active", ["organization_id"]
    )
    op.create_index(
        "ix_compute_usage_active_user", "compute_usage_active", ["user_id"]
    )

    op.execute(_SYNC_ATTEMPT_FN)
    op.execute(_SYNC_START_FN)
    op.execute(_SYNC_CLOSE_FN)
    op.execute(
        "CREATE TRIGGER trg_compute_usage_attempts_active "
        "AFTER INSERT ON compute_usage_attempts "
        "FOR EACH ROW EXECUTE FUNCTION sync_compute_usage_active_on_attempt();"
    )
    op.execute(
        "CREATE TRIGGER trg_compute_usage_starts_active "
        "AFTER INSERT ON compute_usage_starts "
        "FOR EACH ROW EXECUTE FUNCTION sync_compute_usage_active_on_start();"
    )
    op.execute(
        "CREATE TRIGGER trg_compute_usage_closes_active "
        "AFTER INSERT ON compute_usage_closes "
        "FOR EACH ROW EXECUTE FUNCTION sync_compute_usage_active_on_close();"
    )
    # bounded: inserts only open attempts (no close row) into new active table
    op.execute(_BACKFILL_ACTIVE_SQL)
    op.execute("ANALYZE compute_usage_active")


def downgrade() -> None:
    """Drop active-sync triggers, functions, and both start/active tables."""
    op.execute(
        "DROP TRIGGER IF EXISTS trg_compute_usage_closes_active "
        "ON compute_usage_closes;"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_compute_usage_starts_active "
        "ON compute_usage_starts;"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_compute_usage_attempts_active "
        "ON compute_usage_attempts;"
    )
    op.execute("DROP FUNCTION IF EXISTS sync_compute_usage_active_on_close();")
    op.execute("DROP FUNCTION IF EXISTS sync_compute_usage_active_on_start();")
    op.execute("DROP FUNCTION IF EXISTS sync_compute_usage_active_on_attempt();")
    op.execute(
        "DROP TRIGGER IF EXISTS trg_compute_usage_starts_append_only "
        "ON compute_usage_starts;"
    )
    op.drop_table("compute_usage_active")
    op.drop_table("compute_usage_starts")
