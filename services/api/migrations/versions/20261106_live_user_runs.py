"""Live user runs: a run that appears, finishes or goes notifies `user_runs:<id>`."""

from alembic import op

revision = "8494e917aa03"
down_revision = "09c37f5a812d"
branch_labels = None
depends_on = None

#: Columns a run list shows that no job's progress moves: a settled group has no
#: `run_group:` subscription. Only harbor runs count; other job kinds are skipped.
USER_RUN_TABLES: tuple[tuple[str, tuple[str, ...]], ...] = (
    # Review note: `status` stays out, as every pending to running move would fire.
    # A finished run's status changes alone only in hand-run backfills
    # (`_promote_graded_jobs`); the worker promotes before its terminal ack. A list
    # open during one catches up on its next read.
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
    changed record;
BEGIN
    IF TG_OP = 'DELETE' THEN
        changed := OLD;
    ELSE
        changed := NEW;
    END IF;
    IF TG_TABLE_NAME = 'job_submissions' THEN
        IF changed.kind <> 'harbor_run' THEN
            RETURN NULL;
        END IF;
    END IF;
    IF changed.submitted_by IS NOT NULL THEN
        PERFORM pg_notify('ge_live_changes', 'user_runs:' || changed.submitted_by);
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
