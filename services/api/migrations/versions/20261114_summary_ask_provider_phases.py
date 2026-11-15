"""Ask for a run group's stored row when its job's shipped run tree is recorded.
Revision ID: fcc1fa9bc54b. Revises: f0d2dd002eee."""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "fcc1fa9bc54b"
down_revision: str | None = "f0d2dd002eee"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Review finding shown invalid in part: only the executions branch has a case. No
# production write tells the others apart: launch writes an execution for every grouped
# job, and a regrade job's ship changes nothing the row lists. They stay so this
# mapping is `e7a2c4b8d15f`'s, unchanged.

# Copied from `e7a2c4b8d15f` (20261106_run_group_summaries), which a migration may not
# import: a job's groups, and those of the trial it regrades.
_DIRECT = """SELECT m.group_id FROM run_group_jobs m WHERE m.job_id = {job}
    UNION SELECT a.group_id FROM run_group_attempt_executions a
    WHERE a.job_id = {job}"""
_REPLACED = """SELECT m.group_id FROM trials t
        JOIN run_group_jobs m ON m.job_id = t.job_id WHERE t.trial_id = {trial}
    UNION SELECT a.group_id FROM trials t
        JOIN run_group_attempt_executions a ON a.job_id = t.job_id
        WHERE t.trial_id = {trial}"""
_JOB_GROUPS = f"{_DIRECT} UNION " + _REPLACED.format(
    trial="(SELECT s.retry_of_trial_id FROM job_submissions s WHERE s.job_id = {job})"
)
#: `run_outputs.LOCAL_SHIP_PHASE`, the one phase `trial_policy._run_tree_kept` reads.
_SHIP_PHASE = "grader"

#: Rows this revision adds to the summary ask registry, read by its tests: a ship that
#: misses the terminal commit (upload timeout, `docker_output_backfill`) writes alone.
ASK_TABLES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "job_provider_phases",
        f"""SELECT g.group_id FROM ({_JOB_GROUPS.format(job="r.job_id")}) AS g(group_id)
           WHERE r.phase = '{_SHIP_PHASE}'""",
        # `phase` is a key column, set at insert and never updated, so only
        # `output_digest` needs the update ask.
        ("output_digest",),
    ),
)
#: The `job_submissions` columns `run_group_summaries` asked on before this revision.
_ASKED_BEFORE = (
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
)
#: The registry's `job_submissions` columns from this revision on, read by its tests:
#: the same check reads where a local lane's run tree is and a remote lane's ref.
ASK_COLUMNS = {
    "job_submissions": (*_ASKED_BEFORE, "output_dir", "retained_output_ref"),
}


def _function(table: str, groups: str) -> str:
    """The table's statement ask, as `e7a2c4b8d15f` writes it: one ask per group per
    insert or delete, however many rows it wrote."""
    return f"""
CREATE FUNCTION run_group_ask_{table}() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        INSERT INTO run_group_summary_asks (group_id)
        SELECT DISTINCT asked.group_id FROM ask_old_rows r
        CROSS JOIN LATERAL ({groups}) AS asked(group_id)
        WHERE asked.group_id IS NOT NULL;
    ELSE
        INSERT INTO run_group_summary_asks (group_id)
        SELECT DISTINCT asked.group_id FROM ask_new_rows r
        CROSS JOIN LATERAL ({groups}) AS asked(group_id)
        WHERE asked.group_id IS NOT NULL;
    END IF;
    RETURN NULL;
END;
$$;
"""


def _update_function(table: str, groups: str) -> str:
    """The table's row ask for an update of a column the calculator reads, as
    `e7a2c4b8d15f` writes it."""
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


def _ask_on(table: str, columns: Sequence[str]) -> None:
    """Replace *table*'s update ask so it fires when any of *columns* moves."""
    old = ", ".join(f"OLD.{column}" for column in columns)
    new = ", ".join(f"NEW.{column}" for column in columns)
    # 2026-11-15: a 30 s wait held job_submissions per try; 3 s gives up sooner, and
    # the migration retry starts the swap again.
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.execute(f"DROP TRIGGER run_group_ask_update ON {table}")
    op.execute(
        f"""CREATE TRIGGER run_group_ask_update AFTER UPDATE ON {table}
            FOR EACH ROW WHEN (({old}) IS DISTINCT FROM ({new}))
            EXECUTE FUNCTION run_group_ask_update_{table}()"""
    )


def upgrade() -> None:
    """Add each table's asks and ask for the groups its rows feed, then widen the
    `job_submissions` ask: its trigger swap blocks reads to commit, so it comes last."""
    for table, groups, columns in ASK_TABLES:
        op.execute(_function(table, groups))
        op.execute(
            f"""CREATE TRIGGER run_group_ask_insert AFTER INSERT ON {table}
                REFERENCING NEW TABLE AS ask_new_rows
                FOR EACH STATEMENT EXECUTE FUNCTION run_group_ask_{table}()"""
        )
        op.execute(
            f"""CREATE TRIGGER run_group_ask_delete AFTER DELETE ON {table}
                REFERENCING OLD TABLE AS ask_old_rows
                FOR EACH STATEMENT EXECUTE FUNCTION run_group_ask_{table}()"""
        )
        old = ", ".join(f"OLD.{column}" for column in columns)
        new = ", ".join(f"NEW.{column}" for column in columns)
        op.execute(_update_function(table, groups))
        op.execute(
            f"""CREATE TRIGGER run_group_ask_update AFTER UPDATE ON {table}
                FOR EACH ROW WHEN (({old}) IS DISTINCT FROM ({new}))
                EXECUTE FUNCTION run_group_ask_update_{table}()"""
        )
        # Writes before this revision asked nothing: ask as the update ask would have
        # when a row's read columns were set, after the triggers so no write slips by.
        unset = ", ".join("NULL" for _column in columns)
        op.execute(
            f"""INSERT INTO run_group_summary_asks (group_id)
                SELECT DISTINCT asked.group_id FROM {table} AS r
                CROSS JOIN LATERAL ({groups}) AS asked(group_id)
                WHERE asked.group_id IS NOT NULL
                AND ({", ".join(f"r.{column}" for column in columns)})
                    IS DISTINCT FROM ({unset})"""
        )
    # Review finding, shown invalid: the widened columns need no backfill. On a grouped
    # job, `output_dir` is set only by `record_handle`, with `external_ref`, and
    # `retained_output_ref` only by the terminal proof, with `terminal_status`; both
    # are asked columns, so each such commit already asked for the group.
    for table, widened in ASK_COLUMNS.items():
        _ask_on(table, widened)


def downgrade() -> None:
    """Drop the added asks and put the earlier `job_submissions` ask back."""
    for table, _groups, _columns in ASK_TABLES:
        op.execute(f"DROP TRIGGER run_group_ask_update ON {table}")
        op.execute(f"DROP FUNCTION run_group_ask_update_{table}()")
        op.execute(f"DROP TRIGGER run_group_ask_delete ON {table}")
        op.execute(f"DROP TRIGGER run_group_ask_insert ON {table}")
        op.execute(f"DROP FUNCTION run_group_ask_{table}()")
    _ask_on("job_submissions", _ASKED_BEFORE)
