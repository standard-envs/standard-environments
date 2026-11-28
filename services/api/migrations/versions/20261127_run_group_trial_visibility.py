"""Recheck stored trial visibility and refill rows after access changes."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c17a6f4b92de"
down_revision: str | None = "a42c9d3b761e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BENCHMARK_GROUPS = (
    """
SELECT g.group_id FROM run_groups g WHERE g.custom_benchmark_id = r.benchmark_id
UNION
SELECT e.group_id FROM custom_benchmark_tasks member
JOIN run_group_attempt_executions e ON e.task_id = member.task_id
JOIN trials source ON source.job_id = e.job_id
WHERE member.benchmark_id = r.benchmark_id AND source.task_id = member.task_id
UNION
SELECT e.group_id FROM run_group_attempt_executions e
JOIN trials source ON source.job_id = e.job_id
JOIN job_submissions replacement
  ON replacement.retry_of_trial_id = source.trial_id
 AND replacement.grading_purpose = 'replace'
JOIN trials regrade ON regrade.job_id = replacement.job_id
JOIN custom_benchmark_tasks member
  ON member.benchmark_id = r.benchmark_id
 AND member.task_id = regrade.task_id
"""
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
UNION
SELECT e.group_id FROM run_group_attempt_executions e
JOIN trials source ON source.job_id = e.job_id
JOIN job_submissions replacement
  ON replacement.retry_of_trial_id = source.trial_id
 AND replacement.grading_purpose = 'replace'
JOIN trials regrade ON regrade.job_id = replacement.job_id
JOIN task_run_returns returned ON returned.fork_task_id = regrade.task_id
WHERE returned.parent_task_id = task_key
"""


# Visibility inputs that can change the shared row without a user-specific grant.
ASK_TABLES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "custom_benchmarks",
        _BENCHMARK_GROUPS,
        (
            "visibility",
            "published_at",
            "archived_at",
            "deletion_started_at",
        ),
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
    "trials": (*_TRIALS_ASKED_BEFORE, "owner_only", "task_id", "submitted_by"),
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
        f"""CREATE FUNCTION ask_run_groups_for_tasks(task_keys uuid[]) RETURNS void
        LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO run_group_summary_asks (group_id)
            SELECT DISTINCT affected.group_id
            FROM unnest(task_keys) AS target(task_key)
            CROSS JOIN LATERAL (
                {_TASK_GROUPS.replace("task_key", "target.task_key")}
            ) AS affected(group_id)
            WHERE affected.group_id IS NOT NULL;
        END;
        $$"""
    )
    op.execute(
        f"""CREATE FUNCTION ask_run_groups_for_benchmark_tasks(
            task_keys uuid[], benchmark_ids uuid[]
        ) RETURNS void LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO run_group_summary_asks (group_id)
            SELECT DISTINCT affected.group_id
            FROM (
                SELECT found.group_id
                FROM unnest(task_keys) AS target(task_key)
                CROSS JOIN LATERAL (
                    {_TASK_GROUPS.replace("task_key", "target.task_key")}
                ) AS found(group_id)
                UNION
                SELECT g.group_id FROM run_groups g
                WHERE g.custom_benchmark_id = ANY(benchmark_ids)
            ) AS affected
            JOIN run_groups g ON g.group_id = affected.group_id
            WHERE NOT (
                g.campaign_id IS NOT NULL AND g.comparison_id IS NULL
                AND g.custom_benchmark_id IS NOT NULL
                AND g.custom_benchmark_id = ANY(benchmark_ids)
            );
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
        """CREATE FUNCTION run_group_ask_benchmark_task() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            task_keys uuid[];
            benchmark_ids uuid[];
        BEGIN
            IF TG_OP = 'DELETE' THEN
                SELECT array_agg(DISTINCT task_id), array_agg(DISTINCT benchmark_id)
                INTO task_keys, benchmark_ids FROM ask_old_rows;
            ELSIF TG_OP = 'UPDATE' THEN
                IF NOT EXISTS (
                    SELECT 1 FROM ask_old_rows prior_member
                    FULL JOIN ask_new_rows current_member
                        USING (benchmark_id, task_id)
                    WHERE (prior_member.benchmark_id, prior_member.task_id)
                        IS DISTINCT FROM (
                            current_member.benchmark_id, current_member.task_id
                        )
                ) THEN
                    RETURN NULL;
                END IF;
                SELECT array_agg(DISTINCT changed.task_id),
                    array_agg(DISTINCT changed.benchmark_id)
                INTO task_keys, benchmark_ids FROM (
                    SELECT task_id, benchmark_id FROM ask_old_rows
                    UNION
                    SELECT task_id, benchmark_id FROM ask_new_rows
                ) AS changed;
            ELSE
                SELECT array_agg(DISTINCT task_id), array_agg(DISTINCT benchmark_id)
                INTO task_keys, benchmark_ids FROM ask_new_rows;
            END IF;
            PERFORM ask_run_groups_for_benchmark_tasks(task_keys, benchmark_ids);
            RETURN NULL;
        END;
        $$"""
    )
    op.execute(
        """CREATE TRIGGER run_group_ask_benchmark_task_insert
        AFTER INSERT ON custom_benchmark_tasks
        REFERENCING NEW TABLE AS ask_new_rows
        FOR EACH STATEMENT
        EXECUTE FUNCTION run_group_ask_benchmark_task()"""
    )
    op.execute(
        """CREATE TRIGGER run_group_ask_benchmark_task_update
        AFTER UPDATE ON custom_benchmark_tasks
        REFERENCING OLD TABLE AS ask_old_rows NEW TABLE AS ask_new_rows
        FOR EACH STATEMENT
        EXECUTE FUNCTION run_group_ask_benchmark_task()"""
    )
    op.execute(
        """CREATE TRIGGER run_group_ask_benchmark_task_delete
        AFTER DELETE ON custom_benchmark_tasks
        REFERENCING OLD TABLE AS ask_old_rows
        FOR EACH STATEMENT
        EXECUTE FUNCTION run_group_ask_benchmark_task()"""
    )
    op.execute(
        """CREATE FUNCTION run_group_ask_task_return() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                PERFORM ask_run_groups_for_tasks(
                    ARRAY[OLD.fork_task_id, OLD.parent_task_id]
                );
                RETURN NULL;
            END IF;
            IF TG_OP = 'UPDATE' THEN
                PERFORM ask_run_groups_for_tasks(
                    ARRAY[
                        NEW.fork_task_id,
                        NEW.parent_task_id,
                        OLD.fork_task_id,
                        OLD.parent_task_id
                    ]
                );
            ELSE
                PERFORM ask_run_groups_for_tasks(
                    ARRAY[NEW.fork_task_id, NEW.parent_task_id]
                );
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
    """Add the Zero marker and ask for group-level visibility changes."""
    op.add_column("run_group_summaries", sa.Column("trial_data_visible", sa.Boolean()))
    for table, groups, columns in ASK_TABLES:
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
    """Restore prior update asks and remove the Zero marker."""
    op.execute("DROP TRIGGER run_group_ask_task_return ON task_run_returns")
    op.execute("DROP FUNCTION run_group_ask_task_return()")
    op.execute("DROP FUNCTION ask_run_groups_for_tasks(uuid[])")
    op.execute(
        "DROP TRIGGER run_group_ask_benchmark_task_delete ON custom_benchmark_tasks"
    )
    op.execute(
        "DROP TRIGGER run_group_ask_benchmark_task_update ON custom_benchmark_tasks"
    )
    op.execute(
        "DROP TRIGGER run_group_ask_benchmark_task_insert ON custom_benchmark_tasks"
    )
    op.execute("DROP FUNCTION run_group_ask_benchmark_task()")
    op.execute(
        "DROP FUNCTION ask_run_groups_for_benchmark_tasks(uuid[], uuid[])"
    )
    op.execute("DROP TRIGGER run_group_ask_task_update ON tasks")
    op.execute("DROP FUNCTION run_group_ask_task_update()")
    op.execute("DROP FUNCTION ask_run_groups_for_task(uuid)")
    op.execute("DROP TRIGGER run_group_ask_update ON custom_benchmarks")
    op.execute("DROP FUNCTION run_group_ask_update_custom_benchmarks()")
    _replace_update_ask("trials", _TRIALS_ASKED_BEFORE)
    _replace_update_ask("job_submissions", _JOB_SUBMISSIONS_ASKED_BEFORE)
    op.drop_column("run_group_summaries", "trial_data_visible")
