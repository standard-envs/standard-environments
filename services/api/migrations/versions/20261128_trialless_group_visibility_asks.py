"""Ask for group summaries when a task change affects a job with no trial yet."""

from collections.abc import Sequence

from alembic import op

revision: str = "75f64c52890d"
down_revision: str | Sequence[str] | None = "b4d81f3c6e27"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The trial-backed dependencies from c17a6f4b92de, also used on downgrade.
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

_HAS_NO_TRIAL = "NOT EXISTS (SELECT 1 FROM trials t WHERE t.job_id = e.job_id)"
_TRIALLESS_GROUPS = f"""
SELECT e.group_id FROM run_group_attempt_executions e
JOIN job_submissions j ON j.job_id = e.job_id
WHERE {_HAS_NO_TRIAL}
  AND (
    e.task_id = task_key
    OR j.task_id = task_key
    OR EXISTS (
        SELECT 1 FROM task_run_returns returned
        WHERE returned.parent_task_id = task_key
          AND (returned.fork_task_id = e.task_id OR returned.fork_task_id = j.task_id)
    )
  )
"""


def _replace_asks(groups: str) -> None:
    """Install the same task dependency lookup for all existing trigger paths."""
    batch_groups = groups.replace("task_key", "target.task_key")
    op.execute(
        f"""CREATE OR REPLACE FUNCTION ask_run_groups_for_task(task_key uuid)
        RETURNS void LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO run_group_summary_asks (group_id)
            SELECT DISTINCT affected.group_id FROM ({groups}) AS affected
            WHERE affected.group_id IS NOT NULL;
        END;
        $$"""
    )
    op.execute(
        f"""CREATE OR REPLACE FUNCTION ask_run_groups_for_tasks(task_keys uuid[])
        RETURNS void LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO run_group_summary_asks (group_id)
            SELECT DISTINCT affected.group_id
            FROM unnest(task_keys) AS target(task_key)
            CROSS JOIN LATERAL ({batch_groups}) AS affected(group_id)
            WHERE affected.group_id IS NOT NULL;
        END;
        $$"""
    )
    op.execute(
        f"""CREATE OR REPLACE FUNCTION ask_run_groups_for_benchmark_tasks(
            task_keys uuid[], benchmark_ids uuid[]
        ) RETURNS void LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO run_group_summary_asks (group_id)
            SELECT DISTINCT affected.group_id
            FROM (
                SELECT found.group_id
                FROM unnest(task_keys) AS target(task_key)
                CROSS JOIN LATERAL ({batch_groups}) AS found(group_id)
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


def upgrade() -> None:
    """Include trial-less executions and ask once for existing stored summaries."""
    _replace_asks(f"{_TASK_GROUPS} UNION {_TRIALLESS_GROUPS}")
    op.execute(
        f"""INSERT INTO run_group_summary_asks (group_id)
        SELECT DISTINCT e.group_id
        FROM run_group_attempt_executions e
        JOIN run_group_summaries s ON s.group_id = e.group_id
        WHERE {_HAS_NO_TRIAL}"""
    )


def downgrade() -> None:
    """Restore the trial-backed dependency lookup."""
    _replace_asks(_TASK_GROUPS)
