"""Unit tests for task_keys SQL builders: visibility predicates, sources, and lock."""

from __future__ import annotations

from ge_api.db.tables.tasks import GENERATED_ORIGIN_UNAPPROVED
from ge_api.services.run_visibility import EVIDENCE_KEY
from ge_api.services.task_keys import (
    SIGNED_IN_KEY,
    SOURCES,
    _keys_select,
    task_key_sql,
)
from ge_core.models.review import ReviewState
from ge_core.models.task import SHARE_SCOPED, TaskVisibility


def test_keys_select_gates_signed_in_and_private_keys_by_visibility() -> None:
    """Every audience and private key clause enforces its visibility and origin gate."""
    sql = " ".join(_keys_select("t.task_id = ANY(:ids)").split())

    assert f"SELECT '{EVIDENCE_KEY}'" in sql
    assert f"SELECT '{SIGNED_IN_KEY}' WHERE audience.signed_in" in sql
    assert f"t.visibility = '{TaskVisibility.BENCHMARK.value}'" in sql
    assert (
        f"(t.visibility = '{TaskVisibility.LISTED.value}'"
        f" AND t.state = '{ReviewState.ACCEPTED.value}')"
    ) in sql
    assert "FROM task_run_returns x JOIN tasks p ON p.task_id = x.parent_task_id" in (
        sql
    )

    unapproved_guard = (
        f"t.generated_origin IS DISTINCT FROM '{GENERATED_ORIGIN_UNAPPROVED}'"
    )
    assert f"({unapproved_guard} AND EXISTS (" in sql
    assert (
        "FROM custom_benchmark_tasks m JOIN custom_benchmarks b"
        " ON b.benchmark_id = m.benchmark_id"
    ) in sql
    assert (
        "b.visibility = 'public' AND b.archived_at IS NULL"
        " AND b.deletion_started_at IS NULL"
    ) in sql

    assert "SELECT 'user:' || t.contributor_id WHERE NOT audience.signed_in" in sql
    scoped = ", ".join(f"'{value}'" for value in sorted(v.value for v in SHARE_SCOPED))
    assert (
        "SELECT 'user:' || s.user_id FROM task_shares s"
        f" WHERE NOT audience.signed_in AND t.visibility IN ({scoped})"
        " AND s.task_id = t.task_id"
    ) in sql
    assert (
        "SELECT 'bench:' || m.benchmark_id FROM custom_benchmark_tasks m"
        f" WHERE NOT audience.signed_in AND {unapproved_guard}"
        " AND m.task_id = t.task_id"
    ) in sql


def test_task_key_sql_orders_locks_and_registers_all_source_triggers() -> None:
    """refresh_task_keys locks operator keys before writes and binds every source."""
    statements = task_key_sql()
    rows_sql, refresh_sql = statements[0], statements[1]
    triggers_sql = "\n".join(statements[2:])

    assert "CREATE FUNCTION task_key_rows(targets uuid[])" in rows_sql
    assert "CREATE FUNCTION refresh_task_keys(targets uuid[])" in refresh_sql
    assert "IF cardinality(targets) = 0 THEN RETURN; END IF;" in " ".join(
        refresh_sql.split()
    )

    lock_pos = refresh_sql.index(
        f"AND key = '{EVIDENCE_KEY}'\n        ORDER BY task_id FOR UPDATE;"
    )
    delete_pos = refresh_sql.index("DELETE FROM task_keys k")
    insert_pos = refresh_sql.index("INSERT INTO task_keys (task_id, key)")
    assert lock_pos < delete_pos < insert_pos
    assert "ON CONFLICT DO NOTHING;" in refresh_sql

    expected_tables = {
        "tasks",
        "task_shares",
        "custom_benchmark_tasks",
        "custom_benchmarks",
        "task_run_returns",
    }
    triggers_norm = " ".join(triggers_sql.split())
    assert {table for table, _named, _cols in SOURCES} == expected_tables
    for table in expected_tables:
        assert f"ON {table} REFERENCING" in triggers_norm
        assert f"FOR EACH STATEMENT EXECUTE FUNCTION task_keys_{table}()" in (
            triggers_norm
        )
