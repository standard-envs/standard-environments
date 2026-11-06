"""Live user runs: a run that appears, finishes or goes notifies `user_runs:<id>`."""

from alembic import op

revision = "8494e917aa03"
down_revision = "09c37f5a812d"
branch_labels = None
depends_on = None

#: The tables a run list reads and the columns it shows that no job's progress moves. A
#: settled group has no `run_group:` subscription, so its own columns are named here.
USER_RUN_TABLES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("job_submissions", ("finished_at", "purged_at")),
    (
        "run_groups",
        (
            "cancel_requested_at",
            "paused_at",
            "reopened_at",
            "selected_task_count",
            "planned_trial_count",
        ),
    ),
)


def upgrade() -> None:
    """One shared notify function and two triggers per table; no row changes."""
    op.execute(
        """
CREATE FUNCTION live_user_runs() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    owner text;
BEGIN
    IF TG_OP = 'DELETE' THEN
        owner := OLD.submitted_by;
    ELSE
        owner := NEW.submitted_by;
    END IF;
    IF owner IS NOT NULL THEN
        PERFORM pg_notify('ge_live_changes', 'user_runs:' || owner);
    END IF;
    RETURN NULL;
END;
$$;
"""
    )
    for table, columns in USER_RUN_TABLES:
        old = ", ".join(f"OLD.{c}" for c in columns)
        new = ", ".join(f"NEW.{c}" for c in columns)
        op.execute(
            f"""CREATE TRIGGER live_user_runs_write AFTER INSERT OR DELETE ON {table}
                FOR EACH ROW EXECUTE FUNCTION live_user_runs()"""
        )
        op.execute(
            f"""CREATE TRIGGER live_user_runs_update AFTER UPDATE ON {table}
                FOR EACH ROW WHEN (({old}) IS DISTINCT FROM ({new}))
                EXECUTE FUNCTION live_user_runs()"""
        )


def downgrade() -> None:
    """Drop the triggers and the function; run lists then hear nothing from these."""
    for table, _columns in USER_RUN_TABLES:
        op.execute(f"DROP TRIGGER live_user_runs_update ON {table}")
        op.execute(f"DROP TRIGGER live_user_runs_write ON {table}")
    op.execute("DROP FUNCTION live_user_runs()")
