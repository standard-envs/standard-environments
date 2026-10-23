"""Project scores in the writing transaction: the queue names the changed job and the
transaction that queued it, and the lease, retry and code-version tables go."""

import logging
from pathlib import Path
from runpy import run_path

import sqlalchemy as sa
from alembic import op

revision = "b9d4f27a6c31"
down_revision = "f3b8d61c0a47"
branch_labels = None
depends_on = None

# Per source: the changed rows' families and job (NULL for a family-wide change), and
# per event the columns a change must touch to matter (UPDATE also watches extras).
TRIAL_JOB = (
    "SELECT t.org, t.name, r.job_id FROM changed c JOIN trials r"
    " ON r.trial_id = c.trial_id JOIN tasks t ON t.task_id = r.task_id"
)
SOURCES = {
    "trials": (
        "SELECT t.org, t.name, c.job_id FROM changed c"
        " JOIN tasks t ON t.task_id = c.task_id"
        " UNION SELECT t.org, t.name, c.job_id FROM changed c"
        " JOIN trials r ON r.job_id = c.job_id JOIN tasks t ON t.task_id = r.task_id",
        "trial_id, job_id, task_id, task_digest, exception_type, started_at,"
        " finished_at, cost_usd, n_input_tokens, n_cache_tokens, n_output_tokens,"
        " harbor_payload, evaluation_config, evaluation_config_digest",
        ", agent_name, artifacts_digest",
    ),
    "trial_rewards": (TRIAL_JOB, "trial_id, dimension, value, status", ""),
    "trial_criterion_results": (
        TRIAL_JOB,
        "trial_id, dimension, criterion_id, score, passed, status, error",
        "",
    ),
    "trial_metric_projections": (
        TRIAL_JOB,
        "trial_id, source_revision, extractor_version, document",
        "",
    ),
    # A job reaches its families through task_id or, for imports with none, its trials.
    "job_submissions": (
        "SELECT t.org, t.name, c.job_id FROM changed c"
        " JOIN tasks t ON t.task_id = c.task_id"
        " UNION SELECT t.org, t.name, c.job_id FROM changed c"
        " JOIN trials r ON r.job_id = c.job_id JOIN tasks t ON t.task_id = r.task_id",
        "job_id, kind, task_id, status, submitted_by, submitted_at, started_at,"
        " purged_at, retry_of_job_id, retry_of_trial_id, source_agent_job_id",
        ", output_dir",
    ),
    "jobs": (
        "SELECT t.org, t.name, c.job_id FROM changed c JOIN job_submissions j"
        " ON j.job_id = c.job_id JOIN tasks t ON t.task_id = j.task_id"
        " UNION SELECT t.org, t.name, c.job_id FROM changed c"
        " JOIN trials r ON r.job_id = c.job_id JOIN tasks t ON t.task_id = r.task_id",
        "job_id, n_total_trials",
        "",
    ),
    "tasks": (
        "SELECT c.org, c.name, NULL::uuid FROM changed c",
        "task_id, org, name, version",
        "",
    ),
    "run_group_attempt_executions": (
        "SELECT t.org, t.name, c.job_id FROM changed c"
        " JOIN tasks t ON t.task_id = c.task_id",
        "task_id, job_id, predecessor_job_id, attempt_number",
        "",
    ),
    "cli_job_imports": (
        "SELECT t.org, t.name, r.job_id FROM changed c"
        " JOIN tasks t ON t.task_id = c.canonical_task_id"
        " LEFT JOIN trials r ON r.trial_id = c.source_trial_id",
        "source_trial_id, canonical_task_id, projection_kind",
        "",
    ),
}
EVENTS = ("INSERT", "UPDATE", "DELETE")
LINEAGE_COLUMNS = ("root_trial_id", "root_agent_job_id")

QUEUE = """
CREATE OR REPLACE FUNCTION queue_score_refresh() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE rows_sql text; changed boolean;
BEGIN
 IF TG_OP = 'UPDATE' THEN
  EXECUTE format(
   'SELECT EXISTS((SELECT %1$s FROM old_score_rows'
   ' EXCEPT SELECT %1$s FROM new_score_rows) UNION ALL'
   ' (SELECT %1$s FROM new_score_rows EXCEPT SELECT %1$s FROM old_score_rows))',
   TG_ARGV[1]) INTO changed;
  IF NOT changed THEN RETURN NULL; END IF;
 END IF;
 rows_sql := CASE TG_OP
  WHEN 'INSERT' THEN 'SELECT * FROM new_score_rows'
  WHEN 'DELETE' THEN 'SELECT * FROM old_score_rows'
  ELSE 'SELECT * FROM old_score_rows UNION ALL SELECT * FROM new_score_rows' END;
 EXECUTE format($query$
  WITH changed AS (%s), families(org, name, job_id) AS (%s)
  INSERT INTO score_refresh_queue(task_org, task_name, job_id)
   SELECT DISTINCT org, name, job_id FROM families WHERE org IS NOT NULL
 $query$, rows_sql, TG_ARGV[0]);
 RETURN NULL;
END $$;
"""

# The old function, restored on downgrade.
OLD_QUEUE = (
    QUEUE.replace(", job_id)\n", ")\n")
    .replace("families(org, name, job_id)", "families")
    .replace("SELECT DISTINCT org, name, job_id", "SELECT DISTINCT org, name")
)

# Comparison pages were dirtied by updating a state row (a failed attempt) or deleting
# it (a finished projection); a queue row is now marked on failure, deleted on success.
QUEUE_TABLE = "score_refresh_queue"
LOCK_NOT_AVAILABLE = "55P03"
log = logging.getLogger("alembic.runtime.migration")
STATE_TABLE = "score_refresh_state"
COMPARISON_EVENTS = ("UPDATE", "DELETE")
TRANSITIONS = {
    "UPDATE": "OLD TABLE AS old_comparison_rows NEW TABLE AS new_comparison_rows",
    "DELETE": "OLD TABLE AS old_comparison_rows",
}


def _l3() -> dict:
    """The L3 migration's comparison-read helpers."""
    return run_path(
        str(Path(__file__).with_name("20261021_stored_leaderboard_reads.py"))
    )


def _source_triggers(sources: dict, *, with_job: bool) -> None:
    """Re-create every score_refresh trigger with its family (and job) query."""
    for table, (families, watched, update_extra) in sources.items():
        query = families if with_job else _without_job(families)
        for event in EVENTS:
            op.execute(
                f"DROP TRIGGER IF EXISTS score_refresh_{event.lower()} ON {table}"
            )
            columns = watched + (update_extra if event == "UPDATE" else "")
            transition = {
                "INSERT": "NEW TABLE AS new_score_rows",
                "UPDATE": "OLD TABLE AS old_score_rows NEW TABLE AS new_score_rows",
                "DELETE": "OLD TABLE AS old_score_rows",
            }[event]
            argument = query.replace("'", "''")
            op.execute(
                f"CREATE TRIGGER score_refresh_{event.lower()} AFTER {event} ON {table}"
                f" REFERENCING {transition} FOR EACH STATEMENT"
                f" EXECUTE FUNCTION queue_score_refresh('{argument}', '{columns}')"
            )


def _without_job(families: str) -> str:
    """The family query as it stood before this revision, with no job column."""
    for job in (", c.job_id", ", r.job_id", ", NULL::uuid"):
        families = families.replace(job, "")
    return families.replace(" LEFT JOIN trials r ON r.trial_id = c.source_trial_id", "")


def _comparison_triggers(table: str) -> None:
    """Point the family-dirtying comparison triggers at *table*."""
    l3 = _l3()
    comparison = l3["_comparison_reads"]()
    erase = f"USING TG_OP = 'DELETE' AND TG_TABLE_NAME <> '{table}';"
    op.execute(l3["_invalidate"](comparison, erase))
    fields = l3["_fields"](comparison, STATE_TABLE).replace("'", "''")
    for event in COMPARISON_EVENTS:
        op.execute(
            f"CREATE TRIGGER comparison_read_dirty_{event.lower()} AFTER {event} "
            f"ON {table} REFERENCING {TRANSITIONS[event]} FOR EACH STATEMENT "
            f"EXECUTE FUNCTION dirty_comparison_reads('{fields}')"
        )
    op.execute(
        comparison["_activation_sql"](
            (*comparison["SOURCES"], l3["OUTCOME_SOURCE"][0], table)
        )
    )


def _lock_tables() -> None:
    """Lock every table this revision alters in one `NOWAIT` grab, retried with none
    held, so a running release's transactions finish instead of deadlocking it."""
    # Review: the comparison activation only replaces functions here; the `LOCK TABLE`
    # on authorization sources sits in `set_sync_authorization_enabled`'s body and
    # runs when that is called, so a writer on `users` does not block this revision.
    tables = (
        *SOURCES,
        "trial_outcomes",
        "projection_versions",
        STATE_TABLE,
        QUEUE_TABLE,
    )
    connection = op.get_bind()
    waiting = False
    while True:
        savepoint = connection.begin_nested()
        try:
            connection.execute(
                sa.text(
                    f"LOCK TABLE {', '.join(tables)} IN ACCESS EXCLUSIVE MODE NOWAIT"
                )
            )
        except sa.exc.DBAPIError as error:
            savepoint.rollback()
            if getattr(error.orig, "sqlstate", None) != LOCK_NOT_AVAILABLE:
                raise
            if not waiting:
                waiting = True
                log.warning("waiting for running transactions: %s", error.orig)
            connection.execute(sa.text("SELECT pg_sleep(0.2)"))
        else:
            savepoint.commit()
            return


def upgrade() -> None:
    """Queue rows carry their job and transaction; rows from before this revision are
    left for the control worker's start-up pass (`project_queued`) to project."""
    _lock_tables()
    op.add_column(QUEUE_TABLE, sa.Column("job_id", sa.Uuid(), nullable=True))
    op.add_column(
        QUEUE_TABLE,
        sa.Column(
            "xact_id",
            sa.BigInteger(),
            nullable=False,
            server_default="0",
        ),
    )
    op.alter_column(QUEUE_TABLE, "xact_id", server_default=sa.text("txid_current()"))
    op.add_column(
        QUEUE_TABLE, sa.Column("failed_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(QUEUE_TABLE, sa.Column("last_error", sa.Text(), nullable=True))
    op.create_index("ix_score_refresh_queue_xact", QUEUE_TABLE, ["xact_id"])
    # `lineage_jobs` finds stored rows by their root trial and root agent job.
    for column in LINEAGE_COLUMNS:
        op.create_index(f"ix_trial_outcomes_{column}", "trial_outcomes", [column])
    op.execute(QUEUE)
    _source_triggers(SOURCES, with_job=True)
    for event in COMPARISON_EVENTS:
        op.execute(
            f"DROP TRIGGER comparison_read_dirty_{event.lower()} ON {STATE_TABLE}"
        )
    _comparison_triggers(QUEUE_TABLE)
    # A family the old loop gave up on keeps its stale mark as a whole-family queue row.
    op.execute(
        f"INSERT INTO {QUEUE_TABLE} (task_org, task_name, failed_at, last_error) "
        f"SELECT task_org, task_name, failed_at, last_error FROM {STATE_TABLE} "
        "WHERE failed_at IS NOT NULL"
    )
    op.drop_table(STATE_TABLE)
    op.drop_table("projection_versions")


def downgrade() -> None:
    """Restore the lease state and code-version tables and the family-only queue."""
    op.create_table(
        "projection_versions",
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("version", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("name", name=op.f("pk_projection_versions")),
    )
    op.create_table(
        STATE_TABLE,
        sa.Column("task_org", sa.Text(), nullable=False),
        sa.Column("task_name", sa.Text(), nullable=False),
        sa.Column("lease_id", sa.Uuid(), nullable=True),
        sa.Column(
            "available_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("failed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint(
            "task_org", "task_name", name=op.f("pk_score_refresh_state")
        ),
    )
    for event in COMPARISON_EVENTS:
        op.execute(
            f"DROP TRIGGER comparison_read_dirty_{event.lower()} ON {QUEUE_TABLE}"
        )
    _comparison_triggers(STATE_TABLE)
    _source_triggers(SOURCES, with_job=False)
    op.execute(OLD_QUEUE)
    for column in LINEAGE_COLUMNS:
        op.drop_index(f"ix_trial_outcomes_{column}", table_name="trial_outcomes")
    op.drop_index("ix_score_refresh_queue_xact", table_name=QUEUE_TABLE)
    for column in ("last_error", "failed_at", "xact_id", "job_id"):
        op.drop_column(QUEUE_TABLE, column)
