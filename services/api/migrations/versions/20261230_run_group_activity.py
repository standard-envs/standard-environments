"""Keep each custom benchmark group's submitter and active flag in a row of its own,
apart from its stored summary (STA-1149, STA-1217). Revision ID: 5d2c9e7b1f46."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "5d2c9e7b1f46"
down_revision = "1034a9c2e4f1"
branch_labels = None
depends_on = None

#: Called by the trigger and, for a row stored before it, by `fill_activity`. It takes
#: values and not the row, so `detail` (up to 170 KB) is never read. NULL is unknown.
_STORE = """
CREATE FUNCTION store_run_group_activity(
    target uuid, benchmark uuid, submitter text, visible boolean, facts jsonb
) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    known_submitter text;
    known_active boolean;
BEGIN
    IF benchmark IS NULL OR NOT EXISTS (
        SELECT FROM run_groups g
        WHERE g.group_id = target AND g.custom_benchmark_id = benchmark
    ) THEN
        DELETE FROM run_group_activity a WHERE a.group_id = target;
        RETURN;
    END IF;
    IF facts ->> 'group_id' = CAST(target AS text) THEN
        IF btrim(submitter) <> '' AND facts -> 'submitted_by' = to_jsonb(submitter) THEN
            known_submitter := submitter;
        END IF;
        -- Strict, so a list or a text in place of a count matches nothing.
        IF visible AND facts -> 'trial_data_visible' = to_jsonb(true)
            AND facts @? 'strict $.progress ? (
                @.queued_count >= 0 && @.queued_count.floor() == @.queued_count
                && @.running_count >= 0 && @.running_count.floor() == @.running_count
            )'
        THEN
            known_active := facts
                @? 'strict $.progress ? (@.queued_count > 0 || @.running_count > 0)';
        END IF;
    END IF;
    -- An upsert that changes nothing would still write the row's lock.
    IF EXISTS (
        SELECT FROM run_group_activity a
        WHERE a.group_id = target
          AND a.submitted_by IS NOT DISTINCT FROM known_submitter
          AND a.active IS NOT DISTINCT FROM known_active
    ) THEN
        RETURN;
    END IF;
    INSERT INTO run_group_activity (group_id, submitted_by, active)
    VALUES (target, known_submitter, known_active)
    ON CONFLICT (group_id) DO UPDATE
    SET submitted_by = EXCLUDED.submitted_by, active = EXCLUDED.active;
END;
$$
"""


def upgrade() -> None:
    """Create the empty table and the trigger; worker start fills the older rows."""
    # bounded: sets session-local lock_timeout matching MIGRATION_LOCK_TIMEOUT_SECONDS.
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.create_table(
        "run_group_activity",
        sa.Column(
            "group_id",
            sa.Uuid(),
            sa.ForeignKey("run_group_summaries.group_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("submitted_by", sa.Text(), nullable=True),
        sa.Column("active", sa.Boolean(), nullable=True),
    )
    op.execute(_STORE)
    op.execute("""
        CREATE FUNCTION project_run_group_activity() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM store_run_group_activity(
                NEW.group_id, NEW.custom_benchmark_id, NEW.submitted_by,
                NEW.trial_data_visible, NEW.summary
            );
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER project_activity
        AFTER INSERT OR UPDATE OF
            custom_benchmark_id, submitted_by, trial_data_visible, summary
        ON run_group_summaries
        FOR EACH ROW EXECUTE FUNCTION project_run_group_activity()
    """)


def downgrade() -> None:
    """Drop the trigger, its functions and the table."""
    # bounded: sets session-local lock_timeout matching MIGRATION_LOCK_TIMEOUT_SECONDS.
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.execute("DROP TRIGGER project_activity ON run_group_summaries")
    op.execute("DROP FUNCTION project_run_group_activity()")
    op.execute(
        "DROP FUNCTION store_run_group_activity(uuid, uuid, text, boolean, jsonb)"
    )
    op.drop_table("run_group_activity")
