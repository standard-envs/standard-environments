"""Notify active benchmark sweeps when external Harbor checks update."""

import sqlalchemy as sa
from alembic import op

revision = "d4b7e2a19c03"
down_revision = "a8c4e1b93f02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Index active sweeps by task list and notify `harbor_sweep:<source_id>`."""
    op.create_index(
        "ix_harbor_check_sweeps_active_task_ids",
        "harbor_check_sweeps",
        ["task_ids"],
        postgresql_using="gin",
        postgresql_where=sa.text("status = 'running'"),
    )
    op.create_index(
        "ix_harbor_check_sweeps_cancelled_current_job",
        "harbor_check_sweeps",
        ["current_job_id"],
        postgresql_where=sa.text("status = 'cancelled' AND current_job_id IS NOT NULL"),
    )
    op.execute(
        """
CREATE FUNCTION live_change_harbor_check_run_sweeps() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    r harbor_check_runs%ROWTYPE;
    sweep_source_id uuid;
BEGIN
    IF TG_OP = 'DELETE' THEN r := OLD; ELSE r := NEW; END IF;
    IF r.task_id IS NOT NULL THEN
        FOR sweep_source_id IN
            SELECT s.source_id
            FROM harbor_check_sweeps s
            WHERE s.status = 'running'
              AND s.task_ids @> ARRAY[r.task_id]
            UNION
            SELECT s.source_id
            FROM harbor_check_sweeps s
            WHERE s.status = 'cancelled'
              AND s.current_job_id = r.job_id
        LOOP
            PERFORM pg_notify(
                'ge_live_changes', 'harbor_sweep:' || sweep_source_id::text
            );
        END LOOP;
    END IF;
    RETURN NULL;
END;
$$
"""
    )
    op.execute(
        """
CREATE TRIGGER sweep_notify_write
    AFTER INSERT OR DELETE ON harbor_check_runs
    FOR EACH ROW EXECUTE FUNCTION live_change_harbor_check_run_sweeps()
"""
    )
    op.execute(
        """
CREATE TRIGGER sweep_notify_update
    AFTER UPDATE ON harbor_check_runs
    FOR EACH ROW WHEN (
        (OLD.passed, OLD.recorded_at, OLD.active)
        IS DISTINCT FROM
        (NEW.passed, NEW.recorded_at, NEW.active)
    )
    EXECUTE FUNCTION live_change_harbor_check_run_sweeps()
"""
    )


def downgrade() -> None:
    """Drop active-sweep check triggers and task-array index."""
    op.execute("DROP TRIGGER sweep_notify_update ON harbor_check_runs")
    op.execute("DROP TRIGGER sweep_notify_write ON harbor_check_runs")
    op.execute("DROP FUNCTION live_change_harbor_check_run_sweeps()")
    op.drop_index(
        "ix_harbor_check_sweeps_cancelled_current_job",
        table_name="harbor_check_sweeps",
    )
    op.drop_index(
        "ix_harbor_check_sweeps_active_task_ids", table_name="harbor_check_sweeps"
    )
