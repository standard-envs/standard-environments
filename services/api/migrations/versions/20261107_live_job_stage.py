"""Live job stage: a run's stage, cancel, error or finish moving sends `job_stage:<id>`.

Revises: 5e1c7a90d2b4
"""

from alembic import op

revision = "4f7c2a9e1b63"
down_revision = "5e1c7a90d2b4"
branch_labels = None
depends_on = None

#: Columns an active row re-reads REST for: its stage chip, cancel request, error line,
#: and its finish (`finished_at`, the run lists' finish signal) with its final fields.
STAGE_COLUMNS = (
    "external_ref",
    "wait_reason",
    "cancel_requested_at",
    "last_error",
    "finished_at",
)


def upgrade() -> None:
    """One notify function and one update trigger; no row changes."""
    op.execute(
        """
CREATE FUNCTION live_job_stage() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.kind = 'harbor_run' THEN
        PERFORM pg_notify('ge_live_changes', 'job_stage:' || NEW.job_id);
    END IF;
    RETURN NULL;
END;
$$;
"""
    )
    old = ", ".join(f"OLD.{c}" for c in STAGE_COLUMNS)
    new = ", ".join(f"NEW.{c}" for c in STAGE_COLUMNS)
    op.execute(
        f"""CREATE TRIGGER live_job_stage_update AFTER UPDATE ON job_submissions
            FOR EACH ROW WHEN (({old}) IS DISTINCT FROM ({new}))
            EXECUTE FUNCTION live_job_stage()"""
    )


def downgrade() -> None:
    """Drop the trigger and the function; a run list then hears `job:` alone."""
    op.execute("DROP TRIGGER live_job_stage_update ON job_submissions")
    op.execute("DROP FUNCTION live_job_stage()")
