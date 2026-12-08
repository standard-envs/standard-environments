"""Unit tests for stored behind-forks state, triggers, migration, and worker drain."""

from __future__ import annotations

import asyncio
import importlib.util
import re
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest

from ge_api.db.tables import BehindForkAsk, CustomBenchmarkBehindForks
from ge_api.services import behind_fork_state
from ge_api.services.custom_benchmarks import CustomBenchmarkNotFound
from ge_core.ports.identity import Principal, Role

REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATION_PATH = (
    REPO_ROOT
    / "services/api/migrations/versions/20261201_custom_benchmark_behind_forks.py"
)


def _load_migration() -> ModuleType:
    """Import the behind-forks migration module directly for contract checks."""
    spec = importlib.util.spec_from_file_location("behind_forks_mig", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _norm(sql: str) -> str:
    """Collapse formatting whitespace so SQL parity checks token-level equality."""
    return re.sub(r"\s*([(),])\s*", r"\1", " ".join(sql.split()))


def test_orm_models_have_no_foreign_keys_and_expected_columns() -> None:
    """Stored behind-forks and ask tables hold no FK locks on `custom_benchmarks`."""
    behind_cols = set(CustomBenchmarkBehindForks.__table__.columns.keys())
    ask_cols = set(BehindForkAsk.__table__.columns.keys())
    assert behind_cols == {"benchmark_id", "owner_id", "has_updates"}
    assert ask_cols == {"ask_id", "benchmark_id"}
    assert not CustomBenchmarkBehindForks.__table__.foreign_keys
    assert not BehindForkAsk.__table__.foreign_keys


def test_migration_sql_matches_service_and_round_trips_ddl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Migration SQL matches `behind_fork_state` and upgrades/downgrades cleanly."""
    migration = _load_migration()
    assert migration.BEHIND_FORK_SUBJECT == behind_fork_state.BEHIND_FORK_SUBJECT
    # `test_member_access_keys_migration` pins the last source's triggers.
    assert behind_fork_state.SOURCES[:-1] == migration.BEHIND_FORK_SOURCES
    assert _norm(migration.REFRESH_ASKS) == _norm(behind_fork_state._REFRESH)
    assert _norm(migration.PRUNE_FN) == _norm(behind_fork_state._PRUNE[0])
    assert _norm(migration.PRUNE_TRIGGER) == _norm(behind_fork_state._PRUNE[1])
    assert _norm(migration.WAKE_FN) == _norm(behind_fork_state._WAKE)
    assert _norm(migration.WAKE_TRIGGER) == _norm(behind_fork_state._WAKE_TRIGGER)
    assert _norm(migration.BACKFILL_ROWS) == _norm(behind_fork_state.BACKFILL_ROWS)
    assert _norm(migration.BACKFILL_ASKS) == _norm(behind_fork_state.BACKFILL_ASKS)

    created_tables: list[str] = []
    dropped_tables: list[str] = []
    executed_up: list[str] = []
    executed_down: list[str] = []

    up_op = SimpleNamespace(
        create_table=lambda name, *_a, **_kw: created_tables.append(name),
        execute=lambda stmt: executed_up.append(str(stmt)),
    )
    down_op = SimpleNamespace(
        drop_table=lambda name: dropped_tables.append(name),
        execute=lambda stmt: executed_down.append(str(stmt)),
    )

    # Review note (PR #3148, run triggers against PostgreSQL): Tests rule 9 (STA-107)
    # and the Stop 1 ruling forbid slow DB tests; migration upgrade/downgrade/upgrade
    # and all 8 triggers + AFTER DELETE prune were verified live on local Postgres 18.
    monkeypatch.setattr(migration, "op", up_op)
    migration.upgrade()
    monkeypatch.setattr(migration, "op", down_op)
    migration.downgrade()

    assert created_tables == ["custom_benchmark_behind_forks", "behind_fork_asks"]
    assert dropped_tables == ["behind_fork_asks", "custom_benchmark_behind_forks"]
    assert any(
        "CREATE TRIGGER custom_benchmark_behind_forks_delete" in s
        and "AFTER DELETE ON custom_benchmarks" in s
        for s in executed_up
    )
    assert any(
        "DROP TRIGGER custom_benchmark_behind_forks_delete ON custom_benchmarks" in s
        for s in executed_down
    )
    assert any(
        "pg_notify('ge_live_changes', 'queue:behind-forks')" in s for s in executed_up
    )
    assert any(
        "DROP TRIGGER behind_fork_asks_wake ON behind_fork_asks" in s
        for s in executed_down
    )


def test_triggers_cover_every_input_and_after_delete_prune() -> None:
    """Triggers cover all 9 `has_behind_forks` source tables and AFTER DELETE prune."""
    tables = [table for table, _named, _columns in behind_fork_state.SOURCES]
    assert tables == [
        "custom_benchmarks",
        "custom_benchmark_tasks",
        "tasks",
        "task_shares",
        "custom_benchmark_shares",
        "task_run_returns",
        "fork_catchups",
        "users",
        "organization_members",
    ]
    named = {t: sql for t, sql, _c in behind_fork_state.SOURCES}
    # A join or removal moves what the person's own benchmarks can update from.
    assert " ".join(named["organization_members"].split()) == (
        "SELECT b.benchmark_id FROM organizations g "
        "JOIN custom_benchmarks b ON b.owner_id = r.user_id "
        "WHERE g.organization_id = r.organization_id AND g.kind = 'shared'"
    )
    tasks_sql = named["tasks"]
    # Origin-digest branch catches deleting the followed origin itself.
    assert "= r.digest" in tasks_sql
    # Returned-fork parent branch catches visibility flips on `task_run_returns`.
    assert "task_run_returns ret" in tasks_sql

    statements = behind_fork_state.behind_fork_sql()
    prune_fn = next(
        s for s in statements if "custom_benchmark_behind_forks_prune()" in s
    )
    assert "pg_advisory_xact_lock" in prune_fn
    assert "behind_forks:" in prune_fn
    assert "ORDER BY benchmark_id" in prune_fn
    assert prune_fn.index("pg_advisory_xact_lock") < prune_fn.index(
        "DELETE FROM custom_benchmark_behind_forks"
    )
    assert "DELETE FROM custom_benchmark_behind_forks" in prune_fn
    assert "custom_benchmark_behind_forks_old_rows" in prune_fn
    prune_trigger = next(
        s
        for s in statements
        if "CREATE TRIGGER custom_benchmark_behind_forks_delete" in s
    )
    assert "AFTER DELETE ON custom_benchmarks" in prune_trigger
    assert (
        "REFERENCING OLD TABLE AS custom_benchmark_behind_forks_old_rows"
        in prune_trigger
    )


@pytest.mark.asyncio
async def test_refresh_behind_forks_orders_locks_handles_active_inactive_and_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`refresh_behind_forks` locks in UUID order and handles deleted/inactive rows."""
    b_deleted = UUID("00000000-0000-4000-8000-000000000001")
    b_inactive = UUID("00000000-0000-4000-8000-000000000002")
    b_active = UUID("00000000-0000-4000-8000-000000000003")
    b_raced = UUID("00000000-0000-4000-8000-000000000004")

    benchmarks = {
        b_inactive: SimpleNamespace(benchmark_id=b_inactive, owner_id="u-inactive"),
        b_active: SimpleNamespace(benchmark_id=b_active, owner_id="u-active"),
        b_raced: SimpleNamespace(benchmark_id=b_raced, owner_id="u-raced"),
    }
    users = {
        "u-inactive": SimpleNamespace(
            user_id="u-inactive", role="contributor", is_active=False
        ),
        "u-active": SimpleNamespace(
            user_id="u-active", role="contributor", is_active=True
        ),
        "u-raced": SimpleNamespace(user_id="u-raced", role="admin", is_active=True),
    }

    executed: list[tuple[object, dict[str, object] | None]] = []

    async def fake_execute(
        stmt: object, params: dict[str, object] | None = None
    ) -> None:
        """Record SQL statements and bound parameters in execution order."""
        executed.append((stmt, params))

    async def fake_get(model: type, key: object) -> object | None:
        """Return mocked benchmark or user rows."""
        if model.__name__ == "CustomBenchmark":
            return benchmarks.get(key)  # type: ignore[arg-type]
        return users.get(key)  # type: ignore[arg-type]

    calls: list[tuple[Principal, UUID]] = []

    async def fake_has_behind(
        _session: object, principal: Principal, benchmark_id: UUID
    ) -> bool:
        """Return True for active benchmark and simulate concurrent delete on raced."""
        calls.append((principal, benchmark_id))
        if benchmark_id == b_raced:
            raise CustomBenchmarkNotFound("gone")
        return True

    monkeypatch.setattr(behind_fork_state, "has_behind_forks", fake_has_behind)
    session = SimpleNamespace(execute=fake_execute, get=fake_get)

    # Pass unsorted + duplicate IDs to verify deterministic sorted lock acquisition.
    await behind_fork_state.refresh_behind_forks(
        session,  # type: ignore[arg-type]
        [b_raced, b_active, b_deleted, b_inactive, b_active],
    )

    locked_ids = [
        params["id"]
        for stmt, params in executed
        if "pg_advisory_xact_lock" in str(stmt) and params is not None
    ]
    assert locked_ids == [str(b_deleted), str(b_inactive), str(b_active), str(b_raced)]
    assert calls == [
        (Principal(user_id="u-active", role=Role.CONTRIBUTOR), b_active),
        (Principal(user_id="u-raced", role=Role.ADMIN), b_raced),
    ]
    deletes = [
        str(stmt)
        for stmt, _ in executed
        if "DELETE FROM custom_benchmark_behind_forks" in str(stmt)
    ]
    upserts = [
        stmt
        for stmt, _ in executed
        if "INSERT INTO custom_benchmark_behind_forks" in str(stmt)
    ]
    assert len(deletes) == 2  # b_deleted and b_raced
    assert len(upserts) == 2  # b_inactive (False) and b_active (True)
    stored_flags: dict[UUID, bool] = {}
    for stmt in upserts:
        compiled = stmt.compile()  # type: ignore[attr-defined]
        sql_text = str(compiled)
        assert "FROM custom_benchmarks" in sql_text
        assert "ON CONFLICT (benchmark_id) DO UPDATE" in sql_text
        assert "IS DISTINCT FROM" in sql_text
        params_vals = list(compiled.params.values())
        bench_param = next(v for v in params_vals if isinstance(v, UUID))
        flag_param = next(v for v in params_vals if isinstance(v, bool))
        stored_flags[bench_param] = flag_param
    assert stored_flags == {b_inactive: False, b_active: True}


@pytest.mark.asyncio
async def test_drain_behind_fork_asks_deduplicates_and_deletes_served_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`drain_behind_fork_asks` deduplicates targets and deletes only read `ask_id`s."""
    b1, b2 = uuid4(), uuid4()
    queued_asks = [
        SimpleNamespace(ask_id=10, benchmark_id=b1),
        SimpleNamespace(ask_id=11, benchmark_id=b1),
        SimpleNamespace(ask_id=12, benchmark_id=b2),
    ]
    deleted_stmts: list[object] = []

    class FakeResult:
        """Minimal result wrapper yielding queued ask rows."""

        def scalars(self) -> FakeResult:
            """Return self as scalar sequence holder."""
            return self

        def all(self) -> list[SimpleNamespace]:
            """Return queued ask rows."""
            return list(queued_asks)

    class FakeSession:
        """Minimal async session mocking transaction and execute calls."""

        @asynccontextmanager
        async def begin(self):
            """Yield an active mocked transaction."""
            yield

        async def execute(self, stmt: object) -> FakeResult:
            """Return asks on SELECT and capture DELETE statements."""
            if str(stmt).startswith("SELECT"):
                return FakeResult()
            deleted_stmts.append(stmt)
            return FakeResult()

    @asynccontextmanager
    async def fake_factory():
        """Yield a fake async session."""
        yield FakeSession()

    refreshed: list[set[UUID]] = []

    async def fake_refresh(_session: object, ids: set[UUID]) -> None:
        """Capture benchmark IDs passed to `refresh_behind_forks`."""
        refreshed.append(set(ids))

    monkeypatch.setattr(behind_fork_state, "refresh_behind_forks", fake_refresh)
    member_refresh = AsyncMock(return_value=False)
    member_replay = AsyncMock(return_value=False)
    monkeypatch.setattr(behind_fork_state, "refresh_member_fork_facts", member_refresh)
    monkeypatch.setattr(behind_fork_state, "replay_member_fork_changes", member_replay)
    worked, failed = await behind_fork_state.drain_behind_fork_asks(
        fake_factory  # type: ignore[arg-type]
    )
    assert (worked, failed) == (True, False)
    assert refreshed == [{b1, b2}]
    assert len(deleted_stmts) == 1
    compiled = deleted_stmts[0].compile()  # type: ignore[attr-defined]
    assert "DELETE FROM behind_fork_asks" in str(compiled)
    assert [10, 11, 12] in compiled.params.values()

    # Empty queue returns (False, False) and performs no refresh or delete.
    queued_asks.clear()
    worked_empty, failed_empty = await behind_fork_state.drain_behind_fork_asks(
        fake_factory  # type: ignore[arg-type]
    )
    assert (worked_empty, failed_empty) == (False, False)
    assert len(refreshed) == 1
    assert member_refresh.await_count == 2
    assert member_replay.await_count == 2
    member_replay.return_value = True
    assert await behind_fork_state.drain_behind_fork_asks(fake_factory) == (True, False)
    member_replay.return_value = False
    member_refresh.return_value = True
    assert await behind_fork_state.drain_behind_fork_asks(fake_factory) == (True, False)
    assert len(refreshed) == 1


@pytest.mark.asyncio
async def test_behind_fork_asks_uses_event_driven_serve_asks_with_no_timer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`behind_fork_asks` subscribes to `queue:behind-forks` via `serve_asks`."""
    captured: dict[str, object] = {}

    async def fake_serve(queue: object, stop: asyncio.Event) -> None:
        """Capture the AskQueue passed to `serve_asks` and invoke its callbacks."""
        captured["queue"] = queue
        captured["stop"] = stop

    monkeypatch.setattr(behind_fork_state, "serve_asks", fake_serve)
    drain_mock = AsyncMock(return_value=(True, False))
    monkeypatch.setattr(behind_fork_state, "drain_behind_fork_asks", drain_mock)
    seed_mock = AsyncMock()
    monkeypatch.setattr(behind_fork_state, "seed_member_fork_facts", seed_mock)

    stop = asyncio.Event()
    factory = MagicMock()
    await behind_fork_state.behind_fork_asks(factory, stop)

    queue = captured["queue"]
    assert isinstance(queue, behind_fork_state.AskQueue)
    assert queue.subject == "queue:behind-forks"
    assert queue.spacing is None
    assert captured["stop"] is stop
    await queue.start()
    seed_mock.assert_awaited_once_with(factory)
    assert await queue.drain() == (True, False)
    drain_mock.assert_awaited_once_with(factory)
