"""A job's planned trials and a route's judge also wake its group's retry state.
Revision ID: 4b8e2c1d9a70. Revises: 541e119e77a0."""

import re

from alembic import op

revision = "4b8e2c1d9a70"
down_revision = "541e119e77a0"
branch_labels = None
depends_on = None

#: The groups a job runs for (first attempt or retried slot), and those of the job
#: whose trial it regrades, as `98f3beea7e7a` builds them.
_GROUPS_OF_JOB = """SELECT 'run_group_retry:' || m.group_id FROM (
    SELECT g.group_id FROM run_group_jobs g WHERE g.job_id IN ({job}, {root})
    UNION SELECT a.group_id FROM run_group_attempt_executions a
    WHERE a.job_id IN ({job}, {root})) m"""


def _groups_of_job(job: str) -> str:
    """The groups a row of job *job* concerns, and those of the trial it regrades."""
    root = (
        "(SELECT t.job_id FROM job_submissions s JOIN trials t"
        f" ON t.trial_id = s.retry_of_trial_id WHERE s.job_id = {job})"
    )
    return _GROUPS_OF_JOB.format(job=job, root=root)


def _notify(rows: str, subjects: str) -> str:
    """Notify each subject once for *rows*, reduced first to the fields `r` reads."""
    fields = ", ".join(dict.fromkeys(re.findall(r"\br\.(\w+)", subjects)))
    return f"""PERFORM pg_notify('ge_live_changes', x.subject) FROM (
        SELECT DISTINCT w.subject FROM (SELECT DISTINCT {fields} FROM {rows}) r
        CROSS JOIN LATERAL ({subjects}) AS w(subject)
        WHERE w.subject IS NOT NULL) x;"""


def _function(table: str, subjects: str, columns: tuple[str, ...]) -> str:
    """The table's per-statement notify function, updated rows filtered by *columns*."""
    old = ", ".join(f"o.{c}" for c in columns)
    new = ", ".join(f"n.{c}" for c in columns)
    moved = (
        "(SELECT n.* FROM retry_new n WHERE NOT EXISTS (SELECT 1 FROM retry_old o"
        f" WHERE o.job_id = n.job_id AND ({old}) IS NOT DISTINCT FROM ({new})))"
        " AS moved"
    )
    update = (
        f"ELSIF TG_OP = 'UPDATE' THEN {_notify(moved, subjects)}" if columns else ""
    )
    return f"""
CREATE OR REPLACE FUNCTION live_run_group_retry_{table}() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN {_notify("retry_new", subjects)}
    ELSIF TG_OP = 'DELETE' THEN {_notify("retry_old", subjects)}
    {update}
    END IF;
    RETURN NULL;
END;
$$;
"""


def _tables(
    jobs: tuple[str, ...], routes: tuple[str, ...]
) -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    """The two functions the source proof reads, watching each table's own columns."""
    return (
        ("jobs", _groups_of_job("r.job_id"), jobs),
        ("job_gateway_routes", _groups_of_job("r.job_id"), routes),
    )


#: Each table's newly watched columns; `_function` pairs rows by `job_id` itself.
WATCHED = (
    ("jobs", ("n_total_trials",)),
    ("job_gateway_routes", ("judge_model",)),
)


def upgrade() -> None:
    """Watch the planned trial count and the judge the route records."""
    for table, subjects, columns in _tables(WATCHED[0][1], WATCHED[1][1]):
        op.execute(_function(table, subjects, columns))
        # Neither table had a watched column, so neither had an update trigger.
        # Postgres refuses transition tables with a column list, so the statement
        # trigger fires on every UPDATE; the function's anti-join still wakes only
        # rows whose watched columns moved.
        op.execute(
            f"""CREATE TRIGGER live_run_group_retry_update
                AFTER UPDATE ON {table} REFERENCING OLD TABLE AS retry_old
                NEW TABLE AS retry_new FOR EACH STATEMENT
                EXECUTE FUNCTION live_run_group_retry_{table}()"""
        )


def downgrade() -> None:
    """Back to the released bodies, which watched the job id alone."""
    for table, subjects, columns in _tables((), ()):
        op.execute(f"DROP TRIGGER live_run_group_retry_update ON {table}")
        op.execute(_function(table, subjects, columns))
