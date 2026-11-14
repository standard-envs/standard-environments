"""Live retry state: a write that can change it sends `run_group_retry:<group id>`.

Revises: 3b8f6d2a9e71
"""

from alembic import op

revision = "f0d2dd002eee"
down_revision = "3b8f6d2a9e71"
branch_labels = None
depends_on = None

#: The groups a job runs for: its first attempt's membership, or a retried slot's.
_GROUPS_OF_JOB = """SELECT 'run_group_retry:' || m.group_id FROM (
    SELECT g.group_id FROM run_group_jobs g WHERE g.job_id = {job}
    UNION SELECT a.group_id FROM run_group_attempt_executions a
    WHERE a.job_id = {job}) m"""

#: Per table, the subjects a change names and the columns retry state reads, a subset
#: of `run_group:`'s: a run's stage, placement, stockouts and stored cost stay out.
RETRY_TABLES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "job_submissions",
        _GROUPS_OF_JOB.format(job="r.job_id"),
        (
            "status",
            "finished_at",
            "cancel_requested_at",
            "terminal_status",
            "failure_stage",
            "failure_reason",
            "purged_at",
        ),
    ),
    (
        "trials",
        _GROUPS_OF_JOB.format(job="r.job_id"),
        ("job_id", "finished_at", "exception_type", "ingested_at"),
    ),
    (
        "trial_grades",
        _GROUPS_OF_JOB.format(
            job="(SELECT t.job_id FROM trials t WHERE t.trial_id = r.run_trial_id)"
        ),
        ("status", "reward", "counted"),
    ),
    (
        "run_groups",
        "SELECT 'run_group_retry:' || r.group_id",
        (
            "cancel_requested_at",
            "reopened_at",
            "selected_task_count",
            "planned_trial_count",
        ),
    ),
    (
        "run_group_attempt_executions",
        "SELECT 'run_group_retry:' || r.group_id",
        ("job_id", "automatic_retry_decision"),
    ),
)


def _function(table: str, subjects: str) -> str:
    """The table's notify function; Postgres sends it at commit and folds repeats."""
    return f"""
CREATE FUNCTION live_run_group_retry_{table}() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    r {table}%ROWTYPE;
    subject text;
BEGIN
    IF TG_OP = 'DELETE' THEN r := OLD; ELSE r := NEW; END IF;
    FOR subject IN {subjects} LOOP
        IF subject IS NOT NULL THEN
            PERFORM pg_notify('ge_live_changes', subject);
        END IF;
    END LOOP;
    RETURN NULL;
END;
$$;
"""


def upgrade() -> None:
    """Add one notify function and two triggers per table; no row is rewritten."""
    for table, subjects, columns in RETRY_TABLES:
        old = ", ".join(f"OLD.{c}" for c in columns)
        new = ", ".join(f"NEW.{c}" for c in columns)
        op.execute(_function(table, subjects))
        op.execute(
            f"""CREATE TRIGGER live_run_group_retry_write AFTER INSERT OR DELETE
                ON {table} FOR EACH ROW
                EXECUTE FUNCTION live_run_group_retry_{table}()"""
        )
        op.execute(
            f"""CREATE TRIGGER live_run_group_retry_update AFTER UPDATE ON {table}
                FOR EACH ROW WHEN (({old}) IS DISTINCT FROM ({new}))
                EXECUTE FUNCTION live_run_group_retry_{table}()"""
        )


def downgrade() -> None:
    """Drop the triggers and their functions; retry state then hears nothing."""
    for table, _subjects, _columns in RETRY_TABLES:
        op.execute(f"DROP TRIGGER live_run_group_retry_update ON {table}")
        op.execute(f"DROP TRIGGER live_run_group_retry_write ON {table}")
        op.execute(f"DROP FUNCTION live_run_group_retry_{table}()")
