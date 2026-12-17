"""Record each committed change that can move a custom benchmark's ordinary readers'
answer, route it to benchmarks as debt, and store its dependencies (STA-878c)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision: str = "0f5f56b23476"
down_revision: str | Sequence[str] | None = "3df9c1a670b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: The wake each ask sends the worker's consumer, on the queue channel.
WAKE = "pg_notify('ge_worker_queues', 'queue:reader-changes')"

# Frozen copy of `reader_changes.CAPTURE_SOURCES` and `capture_sql()`, held by
# `test_the_migration_captures_each_source_and_drops_on_downgrade`.

# Keys of `changed c`: the rows a statement wrote, or an update's old and new row.
_GROUP_KEYS = (
    "SELECT NULL::uuid, c.group_id, NULL::text, NULL::text, NULL::text FROM changed c"
)
_BENCHMARK_KEYS = (
    "SELECT c.{column}, NULL::uuid, NULL::text, NULL::text, NULL::text FROM changed c"
)
_OWN_FAMILY_KEYS = (
    "SELECT NULL::uuid, NULL::uuid, c.task_org, c.task_name, NULL::text FROM changed c"
)
#: Per source: its events (I, U, D; every source also gets T), the columns an update
#: must change (`*` the whole row, `OF` also listed in `UPDATE OF`), and its rows'
#: keys as (benchmark_id, group_id, org, name, digest).
SOURCES: tuple[tuple[str, str, str, str], ...] = (
    # Every score queue write, its dequeue and its failure: the family it names.
    (
        "score_refresh_queue",
        "IUD",
        "*",
        _OWN_FAMILY_KEYS,
    ),
    (
        "run_groups",
        "IUD",
        "group_id, custom_benchmark_id, owner_only",
        "SELECT c.custom_benchmark_id, c.group_id, NULL::text, NULL::text, NULL::text"
        " FROM changed c",
    ),
    ("run_group_tasks", "IUD", "group_id, task_id, task_digest", _GROUP_KEYS),
    (
        "run_group_task_revisions",
        "IUD",
        "group_id, task_id, revision_digest",
        _GROUP_KEYS,
    ),
    ("run_group_jobs", "IUD", "group_id, task_id, job_id", _GROUP_KEYS),
    (
        "run_group_attempt_executions",
        "IUD",
        "slot_id, group_id, task_id, job_id, attempt_number, predecessor_job_id,"
        " replaces_trial_id",
        _GROUP_KEYS,
    ),
    ("run_group_attempt_slots", "IUD", "slot_id, group_id, task_id", _GROUP_KEYS),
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
    # A member's approval mark hides its whole group, so it asks by the task's groups.
    (
        "tasks",
        "U",
        "task_id, digest, generated_origin",
        "SELECT NULL::uuid, NULL::uuid, c.org, c.name, NULL::text FROM changed c"
        " UNION ALL SELECT NULL::uuid, m.group_id, NULL::text, NULL::text, NULL::text"
        " FROM changed c JOIN run_group_tasks m ON m.task_id = c.task_id",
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
    # The projector's rewrites dequeue a score row; this catches backfills. UPDATE OF
    # is safe: no BEFORE trigger sets a compared column here (ADR-0056 decision 9).
    (
        "trial_outcomes",
        "U",
        "OF trial_id, job_id, task_id, task_org, task_name, task_version, task_digest,"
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
        _OWN_FAMILY_KEYS,
    ),
    (
        "job_outcomes",
        "U",
        "job_id, task_org, task_name, eligible, best_display_reward, trial_count,"
        " graded_count, solved",
        _OWN_FAMILY_KEYS,
    ),
    # Page inputs of one benchmark: its retained membership and saved definitions.
    (
        "benchmark_membership_snapshots",
        "IUD",
        "benchmark_id, digest, members, comparison_source_group_ids,"
        " independent_comparison",
        _BENCHMARK_KEYS.format(column="benchmark_id"),
    ),
    (
        "leaderboard_groups",
        "IUD",
        "custom_benchmark_id, group_id, kind, position, definition",
        _BENCHMARK_KEYS.format(column="custom_benchmark_id"),
    ),
    (
        "leaderboard_model_settings",
        "IUD",
        "custom_benchmark_id, kind, definition",
        _BENCHMARK_KEYS.format(column="custom_benchmark_id"),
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


def _capture_function(table: str, keys: str) -> str:
    """The source's capture: a truncate asks for everything; an update's row or an
    insert's or delete's rows ask by their keys, and an empty statement returns."""
    ask = f"""keyed(benchmark_id, group_id, org, name, digest) AS MATERIALIZED ({keys}),
        families AS (SELECT DISTINCT org, name FROM keyed WHERE org IS NOT NULL)
        INSERT INTO reader_change_asks
            (source, benchmark_ids, group_ids, family_orgs, family_names, digests)
        SELECT TG_TABLE_NAME,
            ARRAY(SELECT DISTINCT benchmark_id FROM keyed
                WHERE benchmark_id IS NOT NULL ORDER BY 1),
            ARRAY(SELECT DISTINCT group_id FROM keyed
                WHERE group_id IS NOT NULL ORDER BY 1),
            ARRAY(SELECT org FROM families ORDER BY org, name),
            ARRAY(SELECT name FROM families ORDER BY org, name),
            ARRAY(SELECT DISTINCT digest FROM keyed WHERE digest IS NOT NULL ORDER BY 1)
        WHERE EXISTS (SELECT 1 FROM keyed WHERE benchmark_id IS NOT NULL
            OR group_id IS NOT NULL OR org IS NOT NULL OR digest IS NOT NULL)"""
    return f"""CREATE FUNCTION capture_reader_change_{table}() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'TRUNCATE' THEN
        INSERT INTO reader_change_asks (source, everything)
            VALUES (TG_TABLE_NAME, true);
    ELSIF TG_OP = 'UPDATE' THEN
        WITH changed AS (SELECT OLD.* UNION ALL SELECT NEW.*),
        {ask};
    ELSIF EXISTS (SELECT FROM reader_rows) THEN
        WITH changed AS (SELECT * FROM reader_rows),
        {ask};
    END IF;
    IF FOUND THEN
        PERFORM {WAKE};
    END IF;
    RETURN NULL;
END;
$$"""


def _capture_triggers(table: str, events: str, columns: str) -> list[str]:
    """The source's triggers: an update per row whose *columns* (or whole row) moved,
    an insert or a delete per statement over its rows, and a truncate."""
    run = f"EXECUTE FUNCTION capture_reader_change_{table}()"
    listed = [name.strip() for name in columns.removeprefix("OF ").split(",")]
    old = ", ".join(f"OLD.{name}" for name in listed)
    new = ", ".join(f"NEW.{name}" for name in listed)
    moved = (
        "OLD IS DISTINCT FROM NEW"
        if columns == "*"
        else f"({old}) IS DISTINCT FROM ({new})"
    )
    update = f"UPDATE OF {', '.join(listed)}" if columns.startswith("OF ") else "UPDATE"
    made = []
    for event, verb, rows in (
        ("I", "INSERT", "REFERENCING NEW TABLE AS reader_rows FOR EACH STATEMENT"),
        ("U", update, f"FOR EACH ROW WHEN ({moved})"),
        ("D", "DELETE", "REFERENCING OLD TABLE AS reader_rows FOR EACH STATEMENT"),
    ):
        if event in events:
            made.append(
                f"CREATE TRIGGER reader_change_{table}_{verb.split()[0].lower()}"
                f" AFTER {verb} ON {table}\n    {rows}\n    {run}"
            )
    made.append(
        f"CREATE TRIGGER reader_change_{table}_truncate AFTER TRUNCATE ON {table}\n"
        f"    FOR EACH STATEMENT {run}"
    )
    return made


def upgrade() -> None:
    """Create the asks and debts tables, the manifest's dependency columns, and each
    source's capture function and triggers."""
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
    for table, events, columns, keys in SOURCES:
        op.execute(_capture_function(table, keys))  # bounded: static DDL, 19 functions
        for statement in _capture_triggers(table, events, columns):
            op.execute(statement)  # bounded: static DDL, 67 triggers; touches no rows


def downgrade() -> None:
    """Drop the capture triggers, their functions, both tables and both columns."""
    for table, *_ in SOURCES:
        for verb in ("insert", "update", "delete", "truncate"):
            op.execute(
                f"DROP TRIGGER IF EXISTS reader_change_{table}_{verb} ON {table}"
            )
        op.execute(f"DROP FUNCTION IF EXISTS capture_reader_change_{table}()")
    op.drop_column("leaderboard_totals_audiences", "held_families")
    op.drop_column("leaderboard_totals_audiences", "group_ids")
    op.drop_table("reader_change_debts")
    op.drop_table("reader_change_asks")
