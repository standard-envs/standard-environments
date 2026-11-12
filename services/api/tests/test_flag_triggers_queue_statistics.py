"""Migration 9c4e7a2d5f18 and the re-key helper: a score queue the planner counts as
empty (production, 2026-11-12) no longer makes a bulk change read it whole per row."""

from __future__ import annotations

from collections.abc import Iterator
from runpy import run_path
from typing import Any

import pytest
import sqlalchemy as sa
from test_round_identity_migration import API_ROOT, _alembic, _dataset
from test_round_identity_task_settings_migration import CONTINUED, _trial

from ge_api.testing import temporary_migrated_database

BEFORE = "e7b2c9d4a1f6"
#: `pg_class` on 2026-11-12: the queue analysed while empty with its pages kept, so the
#: planner counts one row in it; `tasks` and the two indexes the flag query uses.
PRODUCTION = {
    "score_refresh_queue": (133, 0),
    "ix_score_refresh_queue_family": (36, 0),
    "tasks": (21989, 214488),
    "pk_tasks": (983, 217133),
    "uq_tasks_org_name_version": (3443, 217133),
}
FUNCTIONS = ("refresh_stored_page_flags", "refresh_stored_page_mark_flag")


@pytest.fixture
def migration_database(database_url: str) -> Iterator[str]:
    """A physical database at head this test may move between revisions."""
    with temporary_migrated_database(database_url, purpose="flag-stats") as url:
        yield url


def _nodes(plan: Any) -> Iterator[dict]:
    """Every plan node under *plan*, depth first."""
    if isinstance(plan, list):
        for item in plan:
            yield from _nodes(item)
    elif isinstance(plan, dict):
        if "Node Type" in plan:
            yield plan
        for value in plan.values():
            yield from _nodes(value)


def _whole_queue_reads(conn: sa.Connection) -> list[str]:
    """The installed flag functions' statements whose plan reads the queue with no
    family condition, so once per board it reads every queued row."""
    whole = []
    for name in FUNCTIONS:
        source = conn.execute(
            sa.text("SELECT prosrc FROM pg_proc WHERE proname = :name"), {"name": name}
        ).scalar_one()
        for statement in source.split(";"):
            if "UPDATE analyze_" not in statement:
                continue
            statement = statement.replace("v_org", "'org'").replace("v_name", "'name'")
            statement = statement.replace("v_board", "gen_random_uuid()")
            plan = conn.execute(
                sa.text(f"EXPLAIN (FORMAT JSON) {statement}")
            ).scalar_one()
            for node in _nodes(plan):
                if node.get("Relation Name") != "score_refresh_queue":
                    continue
                if "task_org" not in node.get("Index Cond", ""):
                    whole.append(f"{name}: {node['Node Type']}")
    return whole


def test_the_flag_functions_probe_the_queue_by_family(migration_database: str) -> None:
    """With production's statistics the earlier functions read the queue whole and the
    new ones probe it per task, on every stored page table."""
    from alembic import command

    config = _alembic(migration_database)
    engine = sa.create_engine(migration_database.replace("+asyncpg", "+psycopg"))
    try:
        with engine.begin() as conn:
            # Review (needs Postgres 18's `pg_restore_relation_stats`) does not hold:
            # the repo runs 18 everywhere (CONTRIBUTING.md, Cloud SQL `POSTGRES_18`).
            # Its other point stands: autovacuum must not replace the statistics below.
            conn.execute(
                sa.text(
                    "ALTER TABLE score_refresh_queue SET (autovacuum_enabled = false)"
                )
            )
            # The queue fills and empties all day, so its pages stay while its rows go.
            conn.execute(
                sa.text(
                    "INSERT INTO score_refresh_queue (task_org, task_name) "
                    "SELECT 'org', 'task-' || n FROM generate_series(1, 20000) AS n"
                )
            )
            conn.execute(sa.text("DELETE FROM score_refresh_queue"))
        with engine.begin() as conn:
            for relation, (pages, rows) in PRODUCTION.items():
                conn.execute(
                    sa.text(
                        "SELECT pg_restore_relation_stats('schemaname', 'public', "
                        "'relname', CAST(:name AS text), 'relpages', "
                        "CAST(:pages AS integer), "
                        "'reltuples', CAST(:rows AS real))"
                    ),
                    {"name": relation, "pages": pages, "rows": rows},
                )
        with engine.begin() as conn:
            assert _whole_queue_reads(conn) == []
        command.downgrade(config, BEFORE)
        with engine.begin() as conn:
            assert _whole_queue_reads(conn)
        command.upgrade(config, "head")
        with engine.begin() as conn:
            assert _whole_queue_reads(conn) == []
    finally:
        engine.dispose()


async def test_a_re_key_analyses_the_queue_it_fills(migration_database: str) -> None:
    """The re-key counts the rows it queued before the flush that fires a trigger per
    row, so those triggers are planned against the queue's real size."""
    dataset = await _dataset(migration_database)
    helper = run_path(str(API_ROOT / "migrations" / "round_identity_rekey.py"))
    paths = (
        ("judge",),
        ("credential_source",),
        ("agent_options", "continue_until_budget"),
    )
    engine = sa.create_engine(migration_database.replace("+asyncpg", "+psycopg"))
    try:
        with engine.begin() as conn:
            task = conn.execute(
                sa.text(
                    "SELECT t.task_id, t.org, t.name FROM tasks t "
                    "JOIN canonical_dataset_tasks c ON c.task_id = t.task_id "
                    "WHERE c.dataset_id = :dataset LIMIT 1"
                ),
                {"dataset": dataset},
            ).one()
            _trial(conn, CONTINUED, task)
            conn.execute(sa.text("DELETE FROM score_refresh_queue"))
        with engine.begin() as conn:
            helper["rekey"](conn, paths)
            queued = conn.execute(
                sa.text("SELECT count(*) FROM score_refresh_queue")
            ).scalar_one()
            counted = conn.execute(
                sa.text(
                    "SELECT reltuples FROM pg_class "
                    "WHERE oid = 'score_refresh_queue'::regclass"
                )
            ).scalar_one()
            assert queued > 0
            assert counted == queued
    finally:
        engine.dispose()


def test_the_migration_refuses_functions_it_cannot_rewrite() -> None:
    """A flag function that no longer holds the join it replaces stops the upgrade,
    rather than stamping a revision that changed nothing."""
    migration = run_path(
        str(
            API_ROOT
            / "migrations/versions/20261112_flag_triggers_read_queue_by_family.py"
        )
    )
    assert all("OFFSET 0" in function for function in migration["_functions"](True))
    migration["_REPLACED"].clear()
    with pytest.raises(RuntimeError):
        migration["_functions"](True)
