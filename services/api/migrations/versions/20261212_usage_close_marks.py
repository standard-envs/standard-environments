"""Mark terminal jobs that have an outstanding compute usage close."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "b5a9c74e6102"
down_revision = "852b1b2c3d4e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Install durable marks before the historical backfill runs."""
    op.add_column(
        "job_submissions",
        sa.Column(
            "usage_close_pending", sa.Boolean, nullable=False, server_default=sa.false()
        ),
    )
    op.execute("""
        CREATE FUNCTION job_has_open_usage_attempts(owner uuid) RETURNS boolean
        LANGUAGE sql STABLE AS $$
            SELECT EXISTS (
                SELECT 1 FROM compute_usage_attempts a
                WHERE a.subject_kind = 'job' AND a.subject_id = owner::text
                AND NOT EXISTS (
                    SELECT 1 FROM compute_usage_closes c
                    WHERE c.attempt_id = a.attempt_id
                )
            )
        $$
    """)
    op.execute("""
        CREATE FUNCTION mark_job_status_usage_close() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'UPDATE' AND OLD.status IS NOT DISTINCT FROM NEW.status THEN
                RETURN NEW;
            END IF;
            NEW.usage_close_pending := CASE
                WHEN NEW.status IN ('succeeded', 'failed', 'cancelled')
                THEN job_has_open_usage_attempts(NEW.job_id)
                ELSE false
            END;
            RETURN NEW;
        END
        $$
    """)
    op.execute("""
        CREATE TRIGGER mark_job_status_usage_close
        BEFORE INSERT OR UPDATE OF status ON job_submissions
        FOR EACH ROW EXECUTE FUNCTION mark_job_status_usage_close()
    """)
    op.execute("""
        CREATE FUNCTION mark_attempt_usage_close() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            owner uuid;
            mark boolean;
        BEGIN
            IF NOT pg_input_is_valid(NEW.subject_id, 'uuid') THEN
                RETURN NULL;
            END IF;
            owner := NEW.subject_id::uuid;
            IF EXISTS (
                SELECT 1 FROM compute_usage_closes WHERE attempt_id = NEW.attempt_id
            ) THEN
                RETURN NULL;
            END IF;

            SELECT status IN ('succeeded', 'failed', 'cancelled')
                   AND NOT usage_close_pending
            INTO mark FROM job_submissions
            WHERE job_id = owner FOR NO KEY UPDATE;

            IF mark THEN
                UPDATE job_submissions SET usage_close_pending = true
                WHERE job_id = owner;
            END IF;
            RETURN NULL;
        END
        $$
    """)
    # At commit, attempts closed in their own write transaction need no job lock.
    op.execute("""
        CREATE CONSTRAINT TRIGGER mark_attempt_usage_close
        AFTER INSERT ON compute_usage_attempts DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW WHEN (NEW.subject_kind = 'job')
        EXECUTE FUNCTION mark_attempt_usage_close()
    """)


def downgrade() -> None:
    """Remove the mark producers and the flag."""
    op.execute("DROP TRIGGER mark_attempt_usage_close ON compute_usage_attempts")
    op.execute("DROP FUNCTION mark_attempt_usage_close()")
    op.execute("DROP TRIGGER mark_job_status_usage_close ON job_submissions")
    op.execute("DROP FUNCTION mark_job_status_usage_close()")
    op.execute("DROP FUNCTION job_has_open_usage_attempts(uuid)")
    op.drop_column("job_submissions", "usage_close_pending")
