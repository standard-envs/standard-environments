"""Notify open benchmark launch panels when a Harbor-checks sweep changes."""

from alembic import op

revision = "a8c4e1b93f02"
down_revision = "f3a9d7c2e104"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create triggers notifying `harbor_sweep:<source_id>` on sweep changes."""
    op.execute(
        """
CREATE FUNCTION live_change_harbor_check_sweeps() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    r harbor_check_sweeps%ROWTYPE;
BEGIN
    IF TG_OP = 'DELETE' THEN r := OLD; ELSE r := NEW; END IF;
    PERFORM pg_notify('ge_live_changes', 'harbor_sweep:' || r.source_id::text);
    RETURN NULL;
END;
$$
"""
    )
    op.execute(
        """
CREATE TRIGGER live_change_write AFTER INSERT OR DELETE ON harbor_check_sweeps
    FOR EACH ROW EXECUTE FUNCTION live_change_harbor_check_sweeps()
"""
    )
    op.execute(
        """
CREATE TRIGGER live_change_update AFTER UPDATE ON harbor_check_sweeps
    FOR EACH ROW WHEN (
        (OLD.status, OLD.stop_reason, OLD.next_index, OLD.current_job_id, OLD.job_ids)
        IS DISTINCT FROM
        (NEW.status, NEW.stop_reason, NEW.next_index, NEW.current_job_id, NEW.job_ids)
    )
    EXECUTE FUNCTION live_change_harbor_check_sweeps()
"""
    )


def downgrade() -> None:
    """Drop the Harbor-checks sweep live-change triggers."""
    op.execute("DROP TRIGGER live_change_update ON harbor_check_sweeps")
    op.execute("DROP TRIGGER live_change_write ON harbor_check_sweeps")
    op.execute("DROP FUNCTION live_change_harbor_check_sweeps()")
