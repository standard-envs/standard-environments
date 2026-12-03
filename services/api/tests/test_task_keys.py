"""Unit tests for task_keys SQL builders: visibility predicates, sources, and lock."""

from __future__ import annotations

from pathlib import Path
from runpy import run_path
from unittest.mock import Mock

import pytest

from ge_api.db.tables.tasks import GENERATED_ORIGIN_UNAPPROVED
from ge_api.services.run_visibility import EVIDENCE_KEY
from ge_api.services.task_keys import (
    SIGNED_IN_KEY,
    SOURCES,
    task_key_sql,
)
from ge_core.models.review import ReviewState
from ge_core.models.task import SHARE_SCOPED, TaskVisibility


def test_task_key_rows_gates_signed_in_and_private_keys_by_visibility() -> None:
    """task_key_rows enforces audience, origin, archive, and share-scope guards."""
    rows_sql = " ".join(task_key_sql()[0].split())

    assert "CREATE FUNCTION task_key_rows(targets uuid[])" in rows_sql
    assert f"'{EVIDENCE_KEY}'" in rows_sql
    assert f"'{SIGNED_IN_KEY}' WHERE audience.signed_in" in rows_sql
    assert f"visibility = '{TaskVisibility.BENCHMARK.value}'" in rows_sql
    assert (
        f"visibility = '{TaskVisibility.LISTED.value}'"
        f" AND t.state = '{ReviewState.ACCEPTED.value}'"
    ) in rows_sql
    assert "FROM task_run_returns" in rows_sql

    unapproved_guard = (
        f"generated_origin IS DISTINCT FROM '{GENERATED_ORIGIN_UNAPPROVED}'"
    )
    assert unapproved_guard in rows_sql
    assert "FROM custom_benchmark_tasks" in rows_sql
    assert "JOIN custom_benchmarks" in rows_sql
    assert "visibility = 'public'" in rows_sql
    assert "archived_at IS NULL" in rows_sql
    assert "deletion_started_at IS NULL" in rows_sql

    assert "'user:' || t.contributor_id WHERE NOT audience.signed_in" in rows_sql
    scoped = ", ".join(f"'{value}'" for value in sorted(v.value for v in SHARE_SCOPED))
    assert "FROM task_shares" in rows_sql
    assert f"visibility IN ({scoped})" in rows_sql
    assert "WHERE NOT audience.signed_in" in rows_sql
    assert "bench:" in rows_sql


def test_task_key_sql_orders_locks_and_registers_all_source_triggers() -> None:
    """refresh_task_keys locks operator keys before writes and binds every source."""
    statements = task_key_sql()
    refresh_sql = statements[1]
    triggers_norm = " ".join("\n".join(statements[2:]).split())

    assert "CREATE FUNCTION refresh_task_keys(targets uuid[])" in refresh_sql
    assert "IF cardinality(targets) = 0 THEN RETURN; END IF;" in " ".join(
        refresh_sql.split()
    )

    lock_pos = refresh_sql.index(
        f"AND key = '{EVIDENCE_KEY}'\n        ORDER BY task_id FOR UPDATE;"
    )
    delete_pos = refresh_sql.index("DELETE FROM task_keys")
    insert_pos = refresh_sql.index("INSERT INTO task_keys")
    assert lock_pos < delete_pos < insert_pos
    assert "ON CONFLICT DO NOTHING;" in refresh_sql

    expected_columns = {
        "tasks": (
            "task_id",
            "contributor_id",
            "visibility",
            "state",
            "generated_origin",
        ),
        "task_shares": ("task_id", "user_id"),
        "custom_benchmark_tasks": ("benchmark_id", "task_id"),
        "custom_benchmarks": (
            "benchmark_id",
            "visibility",
            "archived_at",
            "deletion_started_at",
        ),
        "task_run_returns": ("fork_task_id", "parent_task_id"),
    }
    expected_named = {
        "tasks": (
            "SELECT r.task_id UNION ALL "
            "SELECT x.fork_task_id FROM task_run_returns x "
            "WHERE x.parent_task_id = r.task_id"
        ),
        "task_shares": "SELECT r.task_id",
        "custom_benchmark_tasks": "SELECT r.task_id",
        "custom_benchmarks": (
            "SELECT m.task_id FROM custom_benchmark_tasks m "
            "WHERE m.benchmark_id = r.benchmark_id"
        ),
        "task_run_returns": "SELECT r.fork_task_id",
    }
    assert {
        table: (" ".join(named.split()), cols) for table, named, cols in SOURCES
    } == {
        table: (expected_named[table], cols) for table, cols in expected_columns.items()
    }
    assert len(statements) == 2 + 4 * len(SOURCES)
    for table, cols in expected_columns.items():
        listed = ", ".join(cols)
        assert f"CROSS JOIN LATERAL ({expected_named[table]}) AS named(task_id)" in (
            triggers_norm
        )
        for event, referencing in (
            ("INSERT", "NEW TABLE AS task_keys_new_rows"),
            ("DELETE", "OLD TABLE AS task_keys_old_rows"),
            (
                "UPDATE",
                "OLD TABLE AS task_keys_old_rows NEW TABLE AS task_keys_new_rows",
            ),
        ):
            assert (
                f"CREATE TRIGGER task_keys_{event.lower()} AFTER {event} ON {table} "
                f"REFERENCING {referencing} "
                f"FOR EACH STATEMENT EXECUTE FUNCTION task_keys_{table}()"
            ) in triggers_norm
        assert (
            f"SELECT {listed} FROM task_keys_old_rows "
            f"EXCEPT SELECT {listed} FROM task_keys_new_rows"
        ) in triggers_norm
        assert (
            f"SELECT {listed} FROM task_keys_new_rows "
            f"EXCEPT SELECT {listed} FROM task_keys_old_rows"
        ) in triggers_norm


def test_task_keys_migration_matches_service_sql_without_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Frozen DDL in 20261129_task_keys.py matches task_key_sql() statement list."""
    migration = run_path(
        str(Path(__file__).parents[1] / "migrations/versions/20261129_task_keys.py")
    )
    operations = Mock()
    monkeypatch.setitem(migration["upgrade"].__globals__, "op", operations)
    migration["upgrade"]()

    executed = [call.args[0] for call in operations.execute.call_args_list]
    service_statements = task_key_sql()
    assert migration["SOURCES"] == SOURCES
    assert migration["ROWS"] == service_statements[0]
    assert migration["REFRESH"] == service_statements[1]
    assert executed[:2] == list(service_statements[:2])
    assert [stmt for stmt in executed if stmt in service_statements[2:]] == list(
        service_statements[2:]
    )
