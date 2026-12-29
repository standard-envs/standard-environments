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
    task_run_key_sql,
)
from ge_core.models.review import ReviewState
from ge_core.models.task import SHARE_SCOPED, TaskVisibility


def test_task_key_rows_gates_signed_in_and_private_keys_by_visibility() -> None:
    """task_key_rows binds audience, origin, archive, and share guards per lateral."""
    rows_sql = " ".join(task_key_sql()[0].split())

    assert "CREATE FUNCTION task_key_rows(targets uuid[])" in rows_sql
    audience_sql, held_sql = rows_sql.split("AS signed_in) audience", 1)

    assert f"t.visibility = '{TaskVisibility.BENCHMARK.value}'" in audience_sql
    assert (
        f"t.visibility = '{TaskVisibility.LISTED.value}'"
        f" AND t.state = '{ReviewState.ACCEPTED.value}'"
    ) in audience_sql
    assert "FROM task_run_returns" in audience_sql
    unapproved_guard = (
        f"t.generated_origin IS DISTINCT FROM '{GENERATED_ORIGIN_UNAPPROVED}'"
    )
    assert (
        f"({unapproved_guard} AND EXISTS (SELECT 1 FROM custom_benchmark_tasks m "
        "JOIN custom_benchmarks b ON b.benchmark_id = m.benchmark_id "
        "WHERE m.task_id = t.task_id AND b.visibility = 'public' "
        "AND b.archived_at IS NULL AND b.deletion_started_at IS NULL))"
    ) in audience_sql

    assert f"'{EVIDENCE_KEY}'" in held_sql
    assert f"'{SIGNED_IN_KEY}' WHERE audience.signed_in" in held_sql
    assert "'user:' || t.contributor_id WHERE NOT audience.signed_in" in held_sql
    scoped = ", ".join(f"'{value}'" for value in sorted(v.value for v in SHARE_SCOPED))
    assert (
        "FROM task_shares s "
        f"WHERE NOT audience.signed_in AND t.visibility IN ({scoped})"
    ) in held_sql
    assert (
        f"SELECT 'bench:' || m.benchmark_id FROM custom_benchmark_tasks m "
        f"WHERE NOT audience.signed_in AND {unapproved_guard} AND m.task_id = t.task_id"
    ) in held_sql


def test_every_benchmark_visible_task_carries_the_signed_in_key() -> None:
    """Visibility alone grants it: `openMemberRows` in `services/zero/src/queries.ts`
    counts these tasks with no key check, so a condition added here must end that."""
    assert SIGNED_IN_KEY == "audience:signed_in"
    rows_sql = " ".join(task_key_sql()[0].split())
    audience_sql, held_sql = rows_sql.split("AS signed_in) audience", 1)
    signed_in = audience_sql.split("CROSS JOIN LATERAL (SELECT ", 1)[1]
    assert signed_in.startswith(
        f"t.visibility = '{TaskVisibility.BENCHMARK.value}' OR "
    )
    assert f"UNION SELECT '{SIGNED_IN_KEY}' WHERE audience.signed_in UNION " in held_sql


@pytest.mark.parametrize("statements", [task_key_sql(), task_run_key_sql()])
def test_a_shared_organizations_private_task_carries_its_members_key(
    statements: tuple[str, ...],
) -> None:
    """Read and run keys name the task's own organization, only a shared one, and skip a
    task open to everyone or awaiting security review."""
    held_sql = " ".join(statements[0].split()).split("AS signed_in) audience", 1)[1]
    assert (
        "UNION SELECT 'org_member:' || o.organization_id FROM organizations o "
        "WHERE NOT audience.signed_in "
        f"AND t.generated_origin IS DISTINCT FROM '{GENERATED_ORIGIN_UNAPPROVED}' "
        "AND o.organization_id = t.organization_id AND o.kind = 'shared'"
    ) in held_sql


def test_refresh_task_keys_locks_operator_row_before_deleting_and_inserting() -> None:
    """refresh_task_keys short-circuits empty input and locks operator keys first."""
    refresh_norm = " ".join(task_key_sql()[1].split())

    assert "CREATE FUNCTION refresh_task_keys(targets uuid[])" in refresh_norm
    assert "IF cardinality(targets) = 0 THEN RETURN; END IF;" in refresh_norm

    lock_stmt = (
        f"PERFORM 1 FROM task_keys WHERE task_id = ANY(targets) "
        f"AND key = '{EVIDENCE_KEY}' ORDER BY task_id FOR UPDATE;"
    )
    delete_stmt = (
        "DELETE FROM task_keys k WHERE k.task_id = ANY(targets) "
        "AND NOT EXISTS ( SELECT 1 FROM task_key_rows(targets) w "
        "WHERE w.task_id = k.task_id AND w.key = k.key);"
    )
    insert_stmt = (
        "INSERT INTO task_keys (task_id, key) "
        "SELECT w.task_id, w.key FROM task_key_rows(targets) w "
        "ON CONFLICT DO NOTHING;"
    )
    assert (
        refresh_norm.index(lock_stmt)
        < refresh_norm.index(delete_stmt)
        < refresh_norm.index(insert_stmt)
    )


def test_task_key_sql_registers_all_source_triggers_and_columns() -> None:
    """task_key_sql wires every source table's named query and statement triggers."""
    statements = task_key_sql()
    triggers_norm = " ".join("\n".join(statements[2:]).split())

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
    # `test_member_access_keys_migration` pins the rows function to the service's.
    assert migration["REFRESH"] == service_statements[1]
    backfill_sql = " ".join(migration["BACKFILL"].split())
    catch_up_sql = " ".join(migration["CATCH_UP"].split())
    assert backfill_sql.startswith("INSERT INTO task_keys (task_id, key)")
    assert "DELETE FROM task_keys" in catch_up_sql
    assert "INSERT INTO task_keys (task_id, key)" in catch_up_sql
    assert executed == [
        migration["ROWS"],
        service_statements[1],
        migration["BACKFILL"],
        *service_statements[2:],
        migration["CATCH_UP"],
    ]
    operations.create_table.assert_called_once()
    operations.create_index.assert_called_once_with(
        "ix_task_keys_key", "task_keys", ["key", "task_id"]
    )
