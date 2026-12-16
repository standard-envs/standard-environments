"""Record each committed change that can move a custom benchmark's ordinary readers'
answer, route it to benchmarks as debt, and store its dependencies (STA-878c)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision: str = "0f5f56b23476"
down_revision: str | Sequence[str] | None = "1024a7c3e9b1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: The wake each ask sends the worker's consumer, on the queue channel.
WAKE = "pg_notify('ge_worker_queues', 'queue:reader-changes')"

# Frozen here, not imported, so later edits elsewhere cannot change what this installs.
# TG_ARGV[0] keys the changed rows; TG_ARGV[1] lists the compared columns ('' = any).
CAPTURE_SQL = f"""
CREATE OR REPLACE FUNCTION capture_reader_change()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    rows_sql text;
    differs boolean;
    asked integer;
BEGIN
    IF TG_OP = 'TRUNCATE' THEN
        INSERT INTO reader_change_asks (source, everything)
            VALUES (TG_TABLE_NAME, true);
        PERFORM {WAKE};
        RETURN NULL;
    END IF;
    IF TG_OP = 'UPDATE' AND TG_ARGV[1] <> '' THEN
        EXECUTE format(
            'SELECT EXISTS((SELECT %1$s FROM reader_old'
            ' EXCEPT SELECT %1$s FROM reader_new) UNION ALL'
            ' (SELECT %1$s FROM reader_new EXCEPT SELECT %1$s FROM reader_old))',
            TG_ARGV[1]) INTO differs;
        IF NOT differs THEN
            RETURN NULL;
        END IF;
    END IF;
    rows_sql := CASE TG_OP
        WHEN 'INSERT' THEN 'SELECT * FROM reader_new'
        WHEN 'DELETE' THEN 'SELECT * FROM reader_old'
        ELSE 'SELECT * FROM reader_old UNION ALL SELECT * FROM reader_new' END;
    EXECUTE format($query$
        WITH changed AS (%s),
        keyed(benchmark_id, group_id, org, name, digest) AS MATERIALIZED (%s),
        families AS (SELECT DISTINCT org, name FROM keyed WHERE org IS NOT NULL)
        INSERT INTO reader_change_asks
            (source, benchmark_ids, group_ids, family_orgs, family_names, digests)
        SELECT %L,
            ARRAY(SELECT DISTINCT benchmark_id FROM keyed
                WHERE benchmark_id IS NOT NULL ORDER BY 1),
            ARRAY(SELECT DISTINCT group_id FROM keyed
                WHERE group_id IS NOT NULL ORDER BY 1),
            ARRAY(SELECT org FROM families ORDER BY org, name),
            ARRAY(SELECT name FROM families ORDER BY org, name),
            ARRAY(SELECT DISTINCT digest FROM keyed WHERE digest IS NOT NULL ORDER BY 1)
        WHERE EXISTS (SELECT 1 FROM keyed WHERE benchmark_id IS NOT NULL
            OR group_id IS NOT NULL OR org IS NOT NULL OR digest IS NOT NULL)
    $query$, rows_sql, TG_ARGV[0], TG_TABLE_NAME);
    GET DIAGNOSTICS asked = ROW_COUNT;
    IF asked > 0 THEN
        PERFORM {WAKE};
    END IF;
    RETURN NULL;
END;
$$
"""

#: Per source: its events (I, U, D; every source also gets T), the columns an UPDATE
#: must change, and its rows' keys as (benchmark_id, group_id, org, name, digest).
GROUP = (
    "SELECT NULL::uuid, c.group_id, NULL::text, NULL::text, NULL::text FROM changed c"
)
BENCHMARK = (
    "SELECT c.{column}, NULL::uuid, NULL::text, NULL::text, NULL::text FROM changed c"
)
OWN_FAMILY = (
    "SELECT NULL::uuid, NULL::uuid, c.task_org, c.task_name, NULL::text FROM changed c"
)
SOURCES: tuple[tuple[str, str, str, str], ...] = (
    # Every score queue write, its dequeue and its failure: the family it names.
    (
        "score_refresh_queue",
        "IUD",
        "queue_id, task_org, task_name, job_id, xact_id, queued_by_insert, drain_only,"
        " queued_at, failed_at, last_error",
        OWN_FAMILY,
    ),
    (
        "run_groups",
        "IUD",
        "group_id, custom_benchmark_id, owner_only",
        "SELECT c.custom_benchmark_id, c.group_id, NULL::text, NULL::text, NULL::text"
        " FROM changed c",
    ),
    ("run_group_tasks", "IUD", "group_id, task_id, task_digest", GROUP),
    ("run_group_task_revisions", "IUD", "group_id, task_id, revision_digest", GROUP),
    ("run_group_jobs", "IUD", "group_id, task_id, job_id", GROUP),
    (
        "run_group_attempt_executions",
        "IUD",
        "slot_id, group_id, task_id, job_id, attempt_number, predecessor_job_id,"
        " replaces_trial_id",
        GROUP,
    ),
    ("run_group_attempt_slots", "IUD", "slot_id, group_id, task_id", GROUP),
    (
        "run_group_attempt_current_executions",
        "IUD",
        "slot_id, attempt_number, job_id",
        "SELECT NULL::uuid, s.group_id, NULL::text, NULL::text, NULL::text"
        " FROM changed c JOIN run_group_attempt_slots s ON s.slot_id = c.slot_id",
    ),
    # A published benchmark's members are public in every benchmark (`public_member`).
    (
        "custom_benchmarks",
        "IUD",
        "benchmark_id, owner_id, visibility, archived_at, deletion_started_at,"
        " leaderboard_task_ids, leaderboard_source_group_id,"
        " leaderboard_ignore_task_versions",
        "SELECT c.benchmark_id, NULL::uuid, t.org, t.name, NULL::text FROM changed c"
        " LEFT JOIN custom_benchmark_tasks m ON m.benchmark_id = c.benchmark_id"
        " LEFT JOIN tasks t ON t.task_id = m.task_id",
    ),
    (
        "custom_benchmark_tasks",
        "IUD",
        "benchmark_id, ordinal, task_id, task_digest",
        "SELECT c.benchmark_id, NULL::uuid, t.org, t.name, NULL::text FROM changed c"
        " LEFT JOIN tasks t ON t.task_id = c.task_id",
    ),
    # The score queue watches every other column the readers' scope reads of a task.
    (
        "tasks",
        "U",
        "task_id, digest",
        "SELECT NULL::uuid, NULL::uuid, c.org, c.name, NULL::text FROM changed c",
    ),
    (
        "task_run_returns",
        "U",
        "fork_task_id, parent_task_id, parent_version, fork_digest",
        "SELECT NULL::uuid, NULL::uuid, c.parent_org, c.parent_name, NULL::text"
        " FROM changed c UNION ALL"
        " SELECT NULL::uuid, NULL::uuid, t.org, t.name, NULL::text FROM changed c"
        " JOIN tasks t ON t.task_id = c.fork_task_id",
    ),
    # The projector's own rewrites dequeue a score row; these catch the backfills.
    (
        "trial_outcomes",
        "U",
        "trial_id, job_id, task_id, task_org, task_name, task_version, task_digest,"
        " root_trial_id, authoritative, eligible, outcome_class, no_answer,"
        " score_reward, display_reward, evaluation_config_digest, contributor_user_id,"
        " order_started_at, root_agent_job_id, root_finished_at, finished_at, cost_usd,"
        " runtime_seconds, is_imported, attempt_count, retained_total_trajectories,"
        " retained_observed_trajectories, retained_estimated_trajectories,"
        " retained_estimated_cost_usd, retained_known_prompt_tokens,"
        " retained_prompt_tokens_covered_trajectories, retained_known_cached_tokens,"
        " retained_cached_tokens_covered_trajectories,"
        " retained_known_completion_tokens,"
        " retained_completion_tokens_covered_trajectories, retained_known_cost_usd,"
        " retained_cost_usd_covered_trajectories, ungraded, usage,"
        " retained_pricing_basis, retained_recorded_cost_scope,"
        " retained_missing_trajectory_inventory, solved, failure_class, refusal",
        OWN_FAMILY,
    ),
    (
        "job_outcomes",
        "U",
        "job_id, task_org, task_name, eligible, best_display_reward, trial_count,"
        " graded_count, solved",
        OWN_FAMILY,
    ),
    (
        "trial_metric_values",
        "I",
        "",
        "SELECT NULL::uuid, NULL::uuid, t.org, t.name, NULL::text FROM changed c"
        " JOIN trials r ON r.trial_id = c.trial_id"
        " JOIN tasks t ON t.task_id = r.task_id",
    ),
    # Page inputs of one benchmark: its retained membership and saved definitions.
    (
        "benchmark_membership_snapshots",
        "IUD",
        "benchmark_id, digest, members, comparison_source_group_ids,"
        " independent_comparison",
        BENCHMARK.format(column="benchmark_id"),
    ),
    (
        "leaderboard_groups",
        "IUD",
        "custom_benchmark_id, group_id, kind, position, definition",
        BENCHMARK.format(column="custom_benchmark_id"),
    ),
    (
        "leaderboard_model_settings",
        "IUD",
        "custom_benchmark_id, kind, definition",
        BENCHMARK.format(column="custom_benchmark_id"),
    ),
    (
        "leaderboard_model_groups",
        "IUD",
        "settings_id, group_id, position, definition",
        "SELECT s.custom_benchmark_id, NULL::uuid, NULL::text, NULL::text, NULL::text"
        " FROM changed c JOIN leaderboard_model_settings s ON s.id = c.settings_id",
    ),
    (
        "configuration_observed_efforts",
        "IU",
        "config_digest, efforts",
        "SELECT NULL::uuid, NULL::uuid, NULL::text, NULL::text, c.config_digest"
        " FROM changed c",
    ),
)

#: Each event's trigger name suffix and its transition tables.
EVENTS = {
    "I": ("insert", "INSERT", "REFERENCING NEW TABLE AS reader_new"),
    "U": (
        "update",
        "UPDATE",
        "REFERENCING OLD TABLE AS reader_old NEW TABLE AS reader_new",
    ),
    "D": ("delete", "DELETE", "REFERENCING OLD TABLE AS reader_old"),
}


def _quoted(text: str) -> str:
    """*text* as a SQL string literal for a trigger argument."""
    return "'" + text.replace("'", "''") + "'"


def triggers() -> list[tuple[str, str, str]]:
    """Each capture trigger as (table, name, CREATE TRIGGER statement)."""
    made = []
    for table, events, columns, keys in SOURCES:
        args = f"{_quoted(keys)}, {_quoted(columns)}"
        for event in events:
            suffix, verb, transition = EVENTS[event]
            name = f"reader_change_{table}_{suffix}"
            made.append(
                (
                    table,
                    name,
                    f"CREATE TRIGGER {name} AFTER {verb} ON {table} {transition}"
                    " FOR EACH STATEMENT EXECUTE FUNCTION"
                    f" capture_reader_change({args})",
                )
            )
        name = f"reader_change_{table}_truncate"
        made.append(
            (
                table,
                name,
                f"CREATE TRIGGER {name} AFTER TRUNCATE ON {table}"
                " FOR EACH STATEMENT EXECUTE FUNCTION capture_reader_change()",
            )
        )
    return made


def upgrade() -> None:
    """Create the asks and debts tables, the manifest's dependency columns, and one
    capture trigger per source and event."""
    op.create_table(
        "reader_change_asks",
        sa.Column(
            "ask_id", sa.BigInteger(), sa.Identity(always=True), primary_key=True
        ),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("benchmark_ids", ARRAY(sa.Uuid())),
        sa.Column("group_ids", ARRAY(sa.Uuid())),
        sa.Column("family_orgs", ARRAY(sa.Text())),
        sa.Column("family_names", ARRAY(sa.Text())),
        sa.Column("digests", ARRAY(sa.Text())),
        sa.Column(
            "everything", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_table(
        "reader_change_debts",
        sa.Column("benchmark_id", sa.Uuid(), primary_key=True),
        sa.Column("ask_id", sa.BigInteger(), primary_key=True),
        sa.Column("family_orgs", ARRAY(sa.Text())),
        sa.Column("family_names", ARRAY(sa.Text())),
    )
    op.add_column(
        "leaderboard_totals_audiences", sa.Column("group_ids", ARRAY(sa.Uuid()))
    )
    op.add_column(
        "leaderboard_totals_audiences", sa.Column("held_families", ARRAY(sa.Text()))
    )
    op.execute(CAPTURE_SQL)
    for _, _, statement in triggers():
        op.execute(statement)


def downgrade() -> None:
    """Drop the capture triggers, their function, both tables and both columns."""
    for table, name, _ in triggers():
        op.execute(f"DROP TRIGGER IF EXISTS {name} ON {table}")
    op.execute("DROP FUNCTION IF EXISTS capture_reader_change()")
    op.drop_column("leaderboard_totals_audiences", "held_families")
    op.drop_column("leaderboard_totals_audiences", "group_ids")
    op.drop_table("reader_change_debts")
    op.drop_table("reader_change_asks")
