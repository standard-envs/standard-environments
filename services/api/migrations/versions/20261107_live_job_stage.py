"""Live job stage: a run whose placement or wait moves notifies `job_stage:<id>`.

Revises: b32e4c81a709
"""

from alembic import op

revision = "4f7c2a9e1b63"
down_revision = "b32e4c81a709"
branch_labels = None
depends_on = None

#: The columns a run's stage chip derives from; Zero carries its status, so a status
#: move alone sends nothing here and costs a run list no read.
STAGE_COLUMNS = ("external_ref", "wait_reason")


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
