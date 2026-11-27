"""Recheck stored trial visibility and refill rows after access changes."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c17a6f4b92de"
down_revision: str | None = "3c5e91a7d2b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BENCHMARK_GROUPS = (
    "SELECT g.group_id FROM run_groups g WHERE g.custom_benchmark_id = r.benchmark_id"
)

# Source trials, regrades and returned forks whose reader set can change with a task.
_TASK_GROUPS = """
SELECT e.group_id FROM run_group_attempt_executions e
JOIN trials t ON t.job_id = e.job_id WHERE t.task_id = task_key
UNION
SELECT e.group_id FROM run_group_attempt_executions e
JOIN trials source ON source.job_id = e.job_id
JOIN job_submissions replacement
  ON replacement.retry_of_trial_id = source.trial_id
 AND replacement.grading_purpose = 'replace'
JOIN trials regrade ON regrade.job_id = replacement.job_id
WHERE regrade.task_id = task_key
UNION
SELECT e.group_id FROM run_group_attempt_executions e
JOIN trials source ON source.job_id = e.job_id
JOIN task_run_returns returned ON returned.fork_task_id = source.task_id
WHERE returned.parent_task_id = task_key
"""


# New visibility inputs that can change the stored row after a share or privacy update.
ASK_TABLES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("custom_benchmark_shares", _BENCHMARK_GROUPS, ()),
    (
        "custom_benchmarks",
        _BENCHMARK_GROUPS,
        (
            "owner_id",
            "visibility",
            "published_at",
            "archived_at",
            "deletion_started_at",
        ),
    ),
    (
        "users",
        "SELECT g.group_id FROM run_groups g WHERE g.owner_only IS FALSE",
        ("role", "is_active"),
    ),
)

_TRIALS_ASKED_BEFORE = (
    "job_id",
    "exception_type",
    "finished_at",
    "harbor_payload",
    "cost_usd",
    "cost_measurement_source",
    "n_output_tokens",
    "evaluation_config_digest",
    "evaluation_config_unrecorded",
)
_JOB_SUBMISSIONS_ASKED_BEFORE = (
    "status",
    "terminal_status",
    "last_error",
    "environment",
    "external_ref",
    "wait_reason",
    "harbor_job_config",
    "credential_source",
    "source_agent_job_id",
    "retry_of_trial_id",
    "grading_purpose",
    "submitted_at",
    "purged_at",
    "output_dir",
    "retained_output_ref",
)
ASK_COLUMNS = {
    "trials": (*_TRIALS_ASKED_BEFORE, "owner_only", "submitted_by", "task_id"),
    "job_submissions": (*_JOB_SUBMISSIONS_ASKED_BEFORE, "submitted_by"),
}


def _update_function(table: str, groups: str) -> str:
    """Ask for each group a changed row contributes to, in the writer's commit."""
    return f"""
CREATE FUNCTION run_group_ask_update_{table}() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    r {table}%ROWTYPE;
BEGIN
    r := NEW;
    INSERT INTO run_group_summary_asks (group_id)
    SELECT DISTINCT asked.group_id FROM ({groups}) AS asked(group_id)
    WHERE asked.group_id IS NOT NULL;
    RETURN NULL;
END;
$$;
"""


def _task_ask_functions() -> None:
    """Create the task lookup and row triggers for visibility-changing writes."""
    op.execute(
        f"""CREATE FUNCTION ask_run_groups_for_task(task_key uuid) RETURNS void
        LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO run_group_summary_asks (group_id)
            SELECT DISTINCT affected.group_id FROM ({_TASK_GROUPS}) AS affected
            WHERE affected.group_id IS NOT NULL;
        END;
        $$"""
    )
    op.execute(
        """CREATE FUNCTION run_group_ask_task_update() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM ask_run_groups_for_task(NEW.task_id);
            RETURN NULL;
        END;
        $$"""
    )
    op.execute(
        """CREATE TRIGGER run_group_ask_task_update
        AFTER UPDATE ON tasks FOR EACH ROW
        WHEN ((OLD.visibility, OLD.state, OLD.generated_origin)
          IS DISTINCT FROM (NEW.visibility, NEW.state, NEW.generated_origin))
        EXECUTE FUNCTION run_group_ask_task_update()"""
    )
    op.execute(
        """CREATE FUNCTION run_group_ask_task_share() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                PERFORM ask_run_groups_for_task(OLD.task_id);
            ELSE
                PERFORM ask_run_groups_for_task(NEW.task_id);
            END IF;
            RETURN NULL;
        END;
        $$"""
    )
    op.execute(
        """CREATE TRIGGER run_group_ask_task_share
        AFTER INSERT OR DELETE ON task_shares FOR EACH ROW
        EXECUTE FUNCTION run_group_ask_task_share()"""
    )
    op.execute(
        """CREATE FUNCTION run_group_ask_benchmark_task() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                PERFORM ask_run_groups_for_task(OLD.task_id);
                INSERT INTO run_group_summary_asks (group_id)
                SELECT g.group_id FROM run_groups g
                WHERE g.custom_benchmark_id = OLD.benchmark_id;
                RETURN NULL;
            END IF;
            PERFORM ask_run_groups_for_task(NEW.task_id);
            INSERT INTO run_group_summary_asks (group_id)
            SELECT g.group_id FROM run_groups g
            WHERE g.custom_benchmark_id = NEW.benchmark_id;
            IF TG_OP = 'UPDATE' THEN
                PERFORM ask_run_groups_for_task(OLD.task_id);
                INSERT INTO run_group_summary_asks (group_id)
                SELECT g.group_id FROM run_groups g
                WHERE g.custom_benchmark_id = OLD.benchmark_id;
            END IF;
            RETURN NULL;
        END;
        $$"""
    )
    op.execute(
        """CREATE TRIGGER run_group_ask_benchmark_task
        AFTER INSERT OR UPDATE OR DELETE ON custom_benchmark_tasks FOR EACH ROW
        EXECUTE FUNCTION run_group_ask_benchmark_task()"""
    )
    op.execute(
        """CREATE FUNCTION run_group_ask_task_return() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                PERFORM ask_run_groups_for_task(OLD.fork_task_id);
                PERFORM ask_run_groups_for_task(OLD.parent_task_id);
                RETURN NULL;
            END IF;
            PERFORM ask_run_groups_for_task(NEW.fork_task_id);
            PERFORM ask_run_groups_for_task(NEW.parent_task_id);
            IF TG_OP = 'UPDATE' THEN
                PERFORM ask_run_groups_for_task(OLD.fork_task_id);
                PERFORM ask_run_groups_for_task(OLD.parent_task_id);
            END IF;
            RETURN NULL;
        END;
        $$"""
    )
    op.execute(
        """CREATE TRIGGER run_group_ask_task_return
        AFTER INSERT OR UPDATE OR DELETE ON task_run_returns FOR EACH ROW
        EXECUTE FUNCTION run_group_ask_task_return()"""
    )


def _replace_update_ask(table: str, columns: Sequence[str]) -> None:
    """Widen an existing row trigger to include the newly read visibility columns."""
    old = ", ".join(f"OLD.{column}" for column in columns)
    new = ", ".join(f"NEW.{column}" for column in columns)
    op.execute(f"DROP TRIGGER run_group_ask_update ON {table}")
    op.execute(
        f"""CREATE TRIGGER run_group_ask_update AFTER UPDATE ON {table}
            FOR EACH ROW WHEN (({old}) IS DISTINCT FROM ({new}))
            EXECUTE FUNCTION run_group_ask_update_{table}()"""
    )


def upgrade() -> None:
    """Add the Zero marker and ask the bounded summary worker on privacy changes."""
    op.add_column("run_group_summaries", sa.Column("trial_data_visible", sa.Boolean()))
    op.execute(
        """CREATE FUNCTION run_group_ask_custom_benchmark_shares() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                INSERT INTO run_group_summary_asks (group_id)
                SELECT DISTINCT g.group_id FROM run_groups g
                JOIN ask_old_rows r ON r.benchmark_id = g.custom_benchmark_id;
            ELSE
                INSERT INTO run_group_summary_asks (group_id)
                SELECT DISTINCT g.group_id FROM run_groups g
                JOIN ask_new_rows r ON r.benchmark_id = g.custom_benchmark_id;
            END IF;
            RETURN NULL;
        END;
        $$"""
    )
    op.execute(
        """CREATE TRIGGER run_group_ask_custom_benchmark_share_insert
            AFTER INSERT ON custom_benchmark_shares
            REFERENCING NEW TABLE AS ask_new_rows
            FOR EACH STATEMENT EXECUTE FUNCTION
            run_group_ask_custom_benchmark_shares()"""
    )
    op.execute(
        """CREATE TRIGGER run_group_ask_custom_benchmark_share_delete
            AFTER DELETE ON custom_benchmark_shares
            REFERENCING OLD TABLE AS ask_old_rows
            FOR EACH STATEMENT EXECUTE FUNCTION
            run_group_ask_custom_benchmark_shares()"""
    )
    for table, groups, columns in ASK_TABLES[1:]:
        op.execute(_update_function(table, groups))
        old = ", ".join(f"OLD.{column}" for column in columns)
        new = ", ".join(f"NEW.{column}" for column in columns)
        op.execute(
            f"""CREATE TRIGGER run_group_ask_update AFTER UPDATE ON {table}
                FOR EACH ROW WHEN (({old}) IS DISTINCT FROM ({new}))
                EXECUTE FUNCTION run_group_ask_update_{table}()"""
        )
    _task_ask_functions()
    _replace_update_ask("trials", ASK_COLUMNS["trials"])
    _replace_update_ask("job_submissions", ASK_COLUMNS["job_submissions"])


def downgrade() -> None:
    """Restore the prior update asks and remove the marker and share triggers."""
    op.execute("DROP TRIGGER run_group_ask_task_return ON task_run_returns")
    op.execute("DROP FUNCTION run_group_ask_task_return()")
    op.execute("DROP TRIGGER run_group_ask_benchmark_task ON custom_benchmark_tasks")
    op.execute("DROP FUNCTION run_group_ask_benchmark_task()")
    op.execute("DROP TRIGGER run_group_ask_task_share ON task_shares")
    op.execute("DROP FUNCTION run_group_ask_task_share()")
    op.execute("DROP TRIGGER run_group_ask_task_update ON tasks")
    op.execute("DROP FUNCTION run_group_ask_task_update()")
    op.execute("DROP FUNCTION ask_run_groups_for_task(uuid)")
    op.execute("DROP TRIGGER run_group_ask_update ON users")
    op.execute("DROP FUNCTION run_group_ask_update_users()")
    op.execute("DROP TRIGGER run_group_ask_update ON custom_benchmarks")
    op.execute("DROP FUNCTION run_group_ask_update_custom_benchmarks()")
    op.execute(
        "DROP TRIGGER run_group_ask_custom_benchmark_share_delete "
        "ON custom_benchmark_shares"
    )
    op.execute(
        "DROP TRIGGER run_group_ask_custom_benchmark_share_insert "
        "ON custom_benchmark_shares"
    )
    op.execute("DROP FUNCTION run_group_ask_custom_benchmark_shares()")
    _replace_update_ask("trials", _TRIALS_ASKED_BEFORE)
    _replace_update_ask("job_submissions", _JOB_SUBMISSIONS_ASKED_BEFORE)
    op.drop_column("run_group_summaries", "trial_data_visible")
