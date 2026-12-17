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


def _model_names() -> tuple[str, str, str]:
    """Return `(table, xor_check_name, transfer_unique_name)` from the ORM model."""
    table = cast(sa.Table, StripeUsageDelivery.__table__)
    xor_checks = [
        c.name
        for c in table.constraints
        if isinstance(c, sa.CheckConstraint)
        and str(c.sqltext)
        == "(attempt_id IS NOT NULL) <> (transfer_event_id IS NOT NULL)"
    ]
    assert len(xor_checks) == 1 and isinstance(xor_checks[0], str)
    transfer_uqs = [
        c.name
        for c in table.constraints
        if isinstance(c, sa.UniqueConstraint)
        and [col.name for col in c.columns] == ["transfer_event_id"]
    ]
    assert len(transfer_uqs) == 1 and isinstance(transfer_uqs[0], str)
    return table.name, xor_checks[0], transfer_uqs[0]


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

    table_name, xor_name, uq_name = _model_names()
    assert table_name == "stripe_usage_deliveries"
    assert xor_name == "ck_stripe_usage_deliveries_exactly_one_source"
    assert uq_name == "uq_stripe_usage_deliveries_transfer_event_id"


def test_migration_revision_chains_on_1024a7c3e9b1() -> None:
    """Migration pins its own revision and parent so later HEAD advances stay valid."""
    module = _load_migration()
    assert module.revision == "c4e8a91b2d70"
    assert module.down_revision == "1024a7c3e9b1"


def test_upgrade_and_downgrade_phase_order_model_names_and_data_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Upgrade attaches UNIQUE USING INDEX after autocommit; downgrade drops cleanly."""
    module = _load_migration()
    table_name, xor_name, uq_name = _model_names()
    added_cols: list[tuple[int, str, str, bool, bool, int]] = []
    altered_cols: list[tuple[int, str, str, bool | None]] = []
    created_checks: list[tuple[int, str, str, str, bool]] = []
    dropped_constraints: list[tuple[str, str]] = []
    dropped_cols: list[tuple[str, str]] = []
    dropped_indexes: list[tuple[int, str, str | None, bool]] = []
    phased_sql: list[tuple[int, str]] = []
    phase = 0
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
        """Expose `as_sql` and advance phase across `autocommit_block`."""

        @property
        def as_sql(self) -> bool:
            """Report whether offline SQL mode is active."""
            return offline

        @contextmanager
        def autocommit_block(self) -> Any:
            """Enter phase 1 inside autocommit and phase 2 upon exit."""
            nonlocal phase, autocommit_entries
            phase = 1
            autocommit_entries += 1
            try:
                yield
            finally:
                phase = 2

    def _exec(sql: str) -> None:
        """Record SQL with its execution phase (0=pre, 1=autocommit, 2=post)."""
        phased_sql.append((phase, sql))

    monkeypatch.setattr(alembic.op, "f", lambda name: name)
    monkeypatch.setattr(alembic.op, "get_context", lambda: _FakeCtx())
    monkeypatch.setattr(alembic.op, "get_bind", lambda: _FakeBind())
    monkeypatch.setattr(
        alembic.op,
        "drop_index",
        lambda name, table_name=None, **kw: dropped_indexes.append(
            (phase, name, table_name, bool(kw.get("postgresql_concurrently")))
        ),
    )
    monkeypatch.setattr(
        alembic.op,
        "add_column",
        lambda table, col, **kw: added_cols.append(
            (
                phase,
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
        lambda table, col, **kw: altered_cols.append(
            (phase, table, col, kw.get("nullable"))
        ),
    )
    monkeypatch.setattr(
        alembic.op,
        "create_check_constraint",
        lambda name, table, expr, **kw: created_checks.append(
            (phase, name, table, expr, bool(kw.get("postgresql_not_valid")))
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
    assert added_cols == [(0, table_name, "transfer_event_id", True, True, 0)]
    assert altered_cols == [(0, table_name, "attempt_id", True)]
    assert created_checks == [
        (
            0,
            xor_name,
            table_name,
            "(attempt_id IS NOT NULL) <> (transfer_event_id IS NOT NULL)",
            True,
        )
    ]

    autocommit_sql = [sql for p, sql in phased_sql if p == 1]
    post_autocommit_sql = [sql for p, sql in phased_sql if p == 2]
    all_upgrade_sql = "\n".join(sql for _, sql in phased_sql)

    assert autocommit_sql == [
        f"CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS {uq_name} "
        f"ON {table_name} (transfer_event_id)",
        f"ALTER TABLE {table_name} VALIDATE CONSTRAINT {xor_name}",
    ]
    # Constraint attachment runs outside autocommit as the final step under env.py's
    # existing lock_timeout, never adding a migration-local timeout.
    assert len(post_autocommit_sql) == 1
    assert (
        f"ADD CONSTRAINT {uq_name} UNIQUE USING INDEX {uq_name}"
        in (post_autocommit_sql[0])
    )
    assert f"'{table_name}'::regclass" in post_autocommit_sql[0]
    assert "pg_constraint" in post_autocommit_sql[0]
    assert phased_sql[-1] == (2, post_autocommit_sql[0])
    assert "UNIQUE (transfer_event_id)" not in all_upgrade_sql
    assert "lock_timeout" not in all_upgrade_sql.lower()
    assert dropped_indexes == []
    assert bind_calls == 1

    # An interrupted concurrent index build (indisvalid=False) is dropped concurrently.
    phase = 0
    index_valid = False
    module.upgrade()
    assert dropped_indexes == [(1, uq_name, table_name, True)]

    # Offline SQL generation skips live catalog inspection while keeping phase order.
    phase = 0
    offline = True
    bind_before = bind_calls
    phased_sql.clear()
    module.upgrade()
    assert bind_calls == bind_before
    assert [sql for p, sql in phased_sql if p == 1] == [
        f"CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS {uq_name} "
        f"ON {table_name} (transfer_event_id)",
        f"ALTER TABLE {table_name} VALIDATE CONSTRAINT {xor_name}",
    ]
    assert len([sql for p, sql in phased_sql if p == 2]) == 1

    # Downgrade stays in one transaction, guards data, and skips redundant DROP INDEX.
    phase = 0
    offline = False
    altered_cols.clear()
    phased_sql.clear()
    autocommit_before = autocommit_entries
    module.downgrade()
    assert autocommit_entries == autocommit_before
    sql = "\n".join(stmt for _, stmt in phased_sql)
    assert f"LOCK TABLE {table_name} IN ACCESS EXCLUSIVE MODE" in sql
    assert "transfer_event_id IS NOT NULL" in sql
    assert "attempt_id IS NULL" in sql
    assert altered_cols == [(0, table_name, "attempt_id", False)]
    assert (table_name, "transfer_event_id") in dropped_cols
    assert (xor_name, table_name) in dropped_constraints
    assert (uq_name, table_name) in dropped_constraints
    assert "DROP INDEX" not in sql
