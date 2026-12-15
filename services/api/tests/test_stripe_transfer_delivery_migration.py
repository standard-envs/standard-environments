"""Schema metadata and migration guards for `20261215_stripe_transfer_deliveries`."""

from __future__ import annotations

from contextlib import contextmanager
from importlib import util as importlib_util
from typing import Any, cast

import alembic.op
import pytest
import sqlalchemy as sa

from ge_api.db.tables import StripeUsageDelivery
from ge_api.testing import API_ROOT

_MIGRATION = (
    API_ROOT / "migrations" / "versions" / "20261215_stripe_transfer_deliveries.py"
)


def _load_migration() -> Any:
    """Load the Stripe transfer delivery migration module from disk."""
    spec = importlib_util.spec_from_file_location(
        "m_20261215_stripe_transfer_deliveries", _MIGRATION
    )
    assert spec is not None and spec.loader is not None
    module = importlib_util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_stripe_usage_delivery_model_has_xor_source_and_no_source_fks() -> None:
    """Outbox allows nullable unique attempt/transfer UUIDs with XOR and no FKs."""
    table = cast(sa.Table, StripeUsageDelivery.__table__)
    cols = table.columns
    assert cols["attempt_id"].nullable is True
    assert cols["attempt_id"].unique is True
    assert len(cols["attempt_id"].foreign_keys) == 0

    assert "transfer_event_id" in cols
    assert cols["transfer_event_id"].nullable is True
    assert cols["transfer_event_id"].unique is True
    assert len(cols["transfer_event_id"].foreign_keys) == 0

    checks = {
        c.name: str(c.sqltext)
        for c in table.constraints
        if isinstance(c, sa.CheckConstraint)
    }
    assert checks["ck_stripe_usage_deliveries_exactly_one_source"] == (
        "(attempt_id IS NOT NULL) <> (transfer_event_id IS NOT NULL)"
    )


def test_migration_revision_chains_on_a17ce025b84d() -> None:
    """Migration pins its own revision and parent so later HEAD advances stay valid."""
    module = _load_migration()
    assert module.revision == "c4e8a91b2d70"
    assert module.down_revision == "a17ce025b84d"


def test_upgrade_and_downgrade_manage_xor_concurrent_index_and_data_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Upgrade builds index/XOR online and idempotently; downgrade guards data."""
    module = _load_migration()
    added_cols: list[tuple[str, str, bool, bool, int]] = []
    altered_cols: list[tuple[str, str, bool | None]] = []
    created_checks: list[tuple[str, str, str, bool]] = []
    dropped_constraints: list[tuple[str, str]] = []
    dropped_cols: list[tuple[str, str]] = []
    dropped_indexes: list[tuple[str, str | None, bool]] = []
    executed: list[str] = []
    autocommit_executed: list[str] = []
    in_autocommit = False
    autocommit_entries = 0
    bind_calls = 0
    index_valid: bool | None = None
    offline = False

    class _FakeScalar:
        """Return the configured `pg_index.indisvalid` state."""

        def scalar(self) -> bool | None:
            """Return *index_valid*."""
            return index_valid

    class _FakeBind:
        """Track catalog queries executed during upgrade."""

        def execute(self, *_a: Any, **_kw: Any) -> _FakeScalar:
            """Record one catalog query and return `_FakeScalar`."""
            nonlocal bind_calls
            bind_calls += 1
            return _FakeScalar()

    class _FakeCtx:
        """Expose `as_sql` and track `autocommit_block` entry."""

        @property
        def as_sql(self) -> bool:
            """Report whether offline SQL mode is active."""
            return offline

        @contextmanager
        def autocommit_block(self) -> Any:
            """Toggle *in_autocommit* around the concurrent DDL block."""
            nonlocal in_autocommit, autocommit_entries
            in_autocommit = True
            autocommit_entries += 1
            try:
                yield
            finally:
                in_autocommit = False

    def _exec(sql: str) -> None:
        """Record SQL executed inside and outside `autocommit_block`."""
        executed.append(sql)
        if in_autocommit:
            autocommit_executed.append(sql)

    monkeypatch.setattr(alembic.op, "f", lambda name: name)
    monkeypatch.setattr(alembic.op, "get_context", lambda: _FakeCtx())
    monkeypatch.setattr(alembic.op, "get_bind", lambda: _FakeBind())
    monkeypatch.setattr(
        alembic.op,
        "drop_index",
        lambda name, table_name=None, **kw: dropped_indexes.append(
            (name, table_name, bool(kw.get("postgresql_concurrently")))
        ),
    )
    monkeypatch.setattr(
        alembic.op,
        "add_column",
        lambda table, col, **kw: added_cols.append(
            (
                table,
                col.name,
                bool(col.nullable),
                bool(kw.get("if_not_exists")),
                len(col.foreign_keys),
            )
        ),
    )
    monkeypatch.setattr(
        alembic.op,
        "alter_column",
        lambda table, col, **kw: altered_cols.append((table, col, kw.get("nullable"))),
    )
    monkeypatch.setattr(
        alembic.op,
        "create_check_constraint",
        lambda name, table, expr, **kw: created_checks.append(
            (name, table, expr, bool(kw.get("postgresql_not_valid")))
        ),
    )
    monkeypatch.setattr(
        alembic.op,
        "drop_constraint",
        lambda name, table, **_kw: dropped_constraints.append((name, table)),
    )
    monkeypatch.setattr(
        alembic.op,
        "drop_column",
        lambda table, col, **_kw: dropped_cols.append((table, col)),
    )
    monkeypatch.setattr(alembic.op, "execute", _exec)

    module.upgrade()
    assert added_cols == [
        ("stripe_usage_deliveries", "transfer_event_id", True, True, 0)
    ]
    assert altered_cols == [("stripe_usage_deliveries", "attempt_id", True)]
    assert created_checks == [
        (
            "ck_stripe_usage_deliveries_exactly_one_source",
            "stripe_usage_deliveries",
            "(attempt_id IS NOT NULL) <> (transfer_event_id IS NOT NULL)",
            True,
        )
    ]
    upgrade_sql = "\n".join(executed)
    autocommit_sql = "\n".join(autocommit_executed)
    assert (
        "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS "
        "uq_stripe_usage_deliveries_transfer_event_id "
        "ON stripe_usage_deliveries (transfer_event_id)" in autocommit_executed
    )
    assert "UNIQUE USING INDEX uq_stripe_usage_deliveries_transfer_event_id" in (
        autocommit_sql
    )
    assert "pg_constraint" in autocommit_sql
    assert "UNIQUE (transfer_event_id)" not in upgrade_sql
    assert (
        "ALTER TABLE stripe_usage_deliveries VALIDATE CONSTRAINT "
        "ck_stripe_usage_deliveries_exactly_one_source" in autocommit_executed
    )
    assert dropped_indexes == []
    assert bind_calls == 1

    # An interrupted concurrent index build (indisvalid=False) is dropped concurrently.
    index_valid = False
    module.upgrade()
    assert dropped_indexes == [
        (
            "uq_stripe_usage_deliveries_transfer_event_id",
            "stripe_usage_deliveries",
            True,
        )
    ]

    # Offline SQL generation skips live catalog inspection while emitting DDL.
    offline = True
    bind_before = bind_calls
    autocommit_executed.clear()
    module.upgrade()
    assert bind_calls == bind_before
    assert (
        "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS "
        "uq_stripe_usage_deliveries_transfer_event_id "
        "ON stripe_usage_deliveries (transfer_event_id)" in autocommit_executed
    )

    # Downgrade stays in a single transaction and guards populated rows.
    offline = False
    altered_cols.clear()
    executed.clear()
    autocommit_before = autocommit_entries
    module.downgrade()
    assert autocommit_entries == autocommit_before
    sql = "\n".join(executed)
    assert "LOCK TABLE stripe_usage_deliveries IN ACCESS EXCLUSIVE MODE" in sql
    assert "transfer_event_id IS NOT NULL" in sql
    assert "attempt_id IS NULL" in sql
    assert altered_cols == [("stripe_usage_deliveries", "attempt_id", False)]
    assert ("stripe_usage_deliveries", "transfer_event_id") in dropped_cols
    assert (
        "ck_stripe_usage_deliveries_exactly_one_source",
        "stripe_usage_deliveries",
    ) in dropped_constraints
    assert (
        "uq_stripe_usage_deliveries_transfer_event_id",
        "stripe_usage_deliveries",
    ) in dropped_constraints
    assert "DROP INDEX IF EXISTS uq_stripe_usage_deliveries_transfer_event_id" in sql
