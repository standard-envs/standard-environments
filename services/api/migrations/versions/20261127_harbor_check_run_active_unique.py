"""Enforce at most one active Harbor-checks run per task or draft revision."""

import sqlalchemy as sa
from alembic import op

revision = "f3a9d7c2e104"
down_revision = "b4e2c8a91d07"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add active subject columns, partial unique indexes, and release triggers."""
    op.add_column(
        "harbor_check_runs",
        sa.Column(
            "task_id",
            sa.Uuid(),
            sa.ForeignKey("tasks.task_id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    op.add_column(
        "harbor_check_runs",
        sa.Column(
            "draft_revision_id",
            sa.Uuid(),
            sa.ForeignKey("draft_revisions.revision_id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "harbor_check_runs",
        sa.Column(
            "active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
    )
    op.execute(
        """
WITH ranked AS (
    SELECT
        h.job_id,
        g.task_id,
        g.draft_revision_id,
        (
            h.recorded_at IS NULL
            AND j.status IN ('pending', 'running')
            AND ROW_NUMBER() OVER (
                PARTITION BY
                    (g.task_id IS NULL),
                    COALESCE(g.task_id, g.draft_revision_id)
                ORDER BY
                    (h.recorded_at IS NULL AND j.status IN ('pending', 'running')) DESC,
                    h.created_at DESC,
                    h.job_id DESC
            ) = 1
        ) AS is_active
    FROM harbor_check_runs h
    JOIN validity_gate_runs g ON g.job_id = h.job_id
    JOIN job_submissions j ON j.job_id = g.job_id
)
UPDATE harbor_check_runs h
SET task_id = ranked.task_id,
    draft_revision_id = ranked.draft_revision_id,
    active = ranked.is_active
FROM ranked
WHERE h.job_id = ranked.job_id
"""
    )
    # Accepted on measurement against ge-dev-pg: 0 duplicate live runs to mark
    # (9 total, 0 live), and policy never rolls back schema (After merge rule 3).
    op.execute(
        """
UPDATE job_submissions j
SET cancel_requested_at = COALESCE(j.cancel_requested_at, NOW())
FROM harbor_check_runs h
WHERE j.job_id = h.job_id
  AND h.active IS FALSE
  AND h.recorded_at IS NULL
  AND j.status IN ('pending', 'running')
"""
    )
    op.create_index(
        "uq_harbor_check_runs_active_task",
        "harbor_check_runs",
        ["task_id"],
        unique=True,
        postgresql_where=sa.text("active AND task_id IS NOT NULL"),
    )
    op.create_index(
        "uq_harbor_check_runs_active_draft",
        "harbor_check_runs",
        ["draft_revision_id"],
        unique=True,
        postgresql_where=sa.text("active AND draft_revision_id IS NOT NULL"),
    )
    op.execute(
        """
CREATE FUNCTION harbor_check_run_clear_active_on_record() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.recorded_at IS NOT NULL THEN
        NEW.active := false;
    END IF;
    RETURN NEW;
END;
$$
"""
    )
    op.execute(
        """
CREATE TRIGGER harbor_check_run_clear_active_on_record
    BEFORE INSERT OR UPDATE OF recorded_at ON harbor_check_runs
    FOR EACH ROW EXECUTE FUNCTION harbor_check_run_clear_active_on_record()
"""
    )
    op.execute(
        """
CREATE FUNCTION harbor_check_run_clear_active_on_job_end() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.status NOT IN ('pending', 'running') THEN
        UPDATE harbor_check_runs
        SET active = false
        WHERE job_id = NEW.job_id AND active;
    END IF;
    RETURN NULL;
END;
$$
"""
    )
    op.execute(
        """
CREATE TRIGGER harbor_check_run_clear_active_on_job_end
    AFTER UPDATE OF status ON job_submissions
    FOR EACH ROW EXECUTE FUNCTION harbor_check_run_clear_active_on_job_end()
"""
    )
    op.execute(
        """
CREATE FUNCTION harbor_check_run_populate_subject() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.task_id IS NULL AND NEW.draft_revision_id IS NULL THEN
        SELECT g.task_id, g.draft_revision_id
        INTO NEW.task_id, NEW.draft_revision_id
        FROM validity_gate_runs g
        WHERE g.job_id = NEW.job_id;
    END IF;
    RETURN NEW;
END;
$$
"""
    )
    op.execute(
        """
CREATE TRIGGER harbor_check_run_populate_subject
    BEFORE INSERT ON harbor_check_runs
    FOR EACH ROW EXECUTE FUNCTION harbor_check_run_populate_subject()
"""
    )


def downgrade() -> None:
    """Drop active subject triggers, partial unique indexes, and columns."""
    op.execute("DROP TRIGGER harbor_check_run_populate_subject ON harbor_check_runs")
    op.execute("DROP FUNCTION harbor_check_run_populate_subject()")
    op.execute(
        "DROP TRIGGER harbor_check_run_clear_active_on_job_end ON job_submissions"
    )
    op.execute("DROP FUNCTION harbor_check_run_clear_active_on_job_end()")
    op.execute(
        "DROP TRIGGER harbor_check_run_clear_active_on_record ON harbor_check_runs"
    )
    op.execute("DROP FUNCTION harbor_check_run_clear_active_on_record()")
    op.drop_index("uq_harbor_check_runs_active_draft", table_name="harbor_check_runs")
    op.drop_index("uq_harbor_check_runs_active_task", table_name="harbor_check_runs")
    op.drop_column("harbor_check_runs", "active")
    op.drop_column("harbor_check_runs", "draft_revision_id")
    op.drop_column("harbor_check_runs", "task_id")
