"""Unit tests for the Compute usage attempt sort-index migration (STA-874)."""

from __future__ import annotations

import io
from contextlib import contextmanager
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script.revision import RevisionMap
from sqlalchemy.dialects import postgresql

from ge_api.db import zero_publication
from ge_api.db.schema_revision import _revisions
from ge_api.db.tables.compute_usage import ComputeUsageAttemptView
from ge_api.testing import API_ROOT

_REVISION = "c874a1f9e302"
_PARENT = "b98c09d51d22"
_TABLE = "compute_usage_attempt_views"
_PUBLICATION = "ge_zero_display"
_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "versions"
    / "20261213_compute_usage_attempt_sort_indexes.py"
)

_EXPECTED_INDEXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "ix_compute_usage_attempt_views_month_user_billed",
        (
            "month",
            "user_id",
            "has_billed DESC",
            "billed_cents DESC",
            "started_at_key DESC",
            "attempt_key",
            "attempt_id",
            "organization_id",
            "feature",
            "owner_key",
        ),
    ),
    (
        "ix_compute_usage_attempt_views_month_user_estimate",
        (
            "month",
            "user_id",
            "has_estimate DESC",
            "estimate_cents DESC",
            "started_at_key DESC",
            "attempt_key",
            "attempt_id",
            "organization_id",
            "feature",
            "owner_key",
        ),
    ),
    (
        "ix_compute_usage_attempt_views_month_user_outcome",
        (
            "month",
            "user_id",
            "outcome DESC",
            "started_at_key DESC",
            "attempt_key",
            "attempt_id",
            "organization_id",
            "feature",
            "owner_key",
        ),
    ),
)


def _compiled_exprs(items: Any) -> tuple[str, ...]:
    """Compile SQLAlchemy index expressions or column names to PostgreSQL text."""
    dialect = postgresql.dialect()
    rendered: list[str] = []
    for item in items:
        if isinstance(item, str):
            rendered.append(item)
        elif isinstance(item, sa.Column):
            rendered.append(item.name)
        else:
            rendered.append(str(item.compile(dialect=dialect)))
    return tuple(rendered)


def test_sort_indexes_revision_descends_from_spend_alerts_with_one_head() -> None:
    """Revision c874a1f9e302 descends from b98c09d51d22 in a single-head graph."""
    versions = API_ROOT / "migrations" / "versions"
    revision_map = RevisionMap(lambda: _revisions(versions))
    revision = revision_map.get_revision(_REVISION)

    assert revision is not None
    assert revision.down_revision == _PARENT
    assert len(revision_map.heads) == 1


def test_model_declares_expected_option_a_plus_sort_indexes() -> None:
    """ComputeUsageAttemptView metadata declares the three sort indexes verbatim."""
    table = ComputeUsageAttemptView.__table__
    assert isinstance(table, sa.Table)
    by_name = {str(index.name): index for index in table.indexes}
    for name, expected_cols in _EXPECTED_INDEXES:
        assert name in by_name
        assert _compiled_exprs(by_name[name].expressions) == expected_cols


def test_upgrade_builds_concurrently_repairs_invalid_only_and_notifies_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Upgrade drops only invalid indexes, creates all three concurrently, and notifies
    Zero once after autocommit completes."""
    module = run_path(str(_MIGRATION))
    events: list[tuple[str, Any]] = []
    in_autocommit = False
    fake_bind = object()

    @contextmanager
    def autocommit_block():
        """Track autocommit scope around concurrent index DDL."""
        nonlocal in_autocommit
        in_autocommit = True
        try:
            yield
        finally:
            in_autocommit = False

    validity_map = {
        "ix_compute_usage_attempt_views_month_user_billed": False,
        "ix_compute_usage_attempt_views_month_user_estimate": True,
        "ix_compute_usage_attempt_views_month_user_outcome": None,
    }

    def execute(stmt: Any, params: dict[str, str]) -> SimpleNamespace:
        """Allow only the bounded pg_index validity lookup in autocommit."""
        assert in_autocommit
        assert str(stmt).startswith("SELECT indisvalid FROM pg_index ")
        return SimpleNamespace(scalar=lambda: validity_map[params["name"]])

    def drop_index(name: str, **kwargs: Any) -> None:
        """Record drops; concurrent drops require autocommit."""
        concurrently = kwargs.get("postgresql_concurrently") is True
        assert in_autocommit or not concurrently
        events.append(
            (
                "drop",
                (name, kwargs["table_name"], concurrently, kwargs.get("if_exists")),
            )
        )

    def create_index(name: str, table: str, columns: list[Any], **kwargs: Any) -> None:
        """Record creates; each must be concurrent and idempotent in autocommit."""
        assert in_autocommit
        assert kwargs["postgresql_concurrently"] is True
        assert kwargs["if_not_exists"] is True
        events.append(("create", (name, table, _compiled_exprs(columns))))

    def notify(connection: Any, publication: str) -> None:
        """Record Zero publication notifications outside autocommit."""
        assert not in_autocommit
        assert connection is fake_bind
        events.append(("notify", publication))

    monkeypatch.setattr(zero_publication, "notify", notify)
    context = SimpleNamespace(as_sql=False, autocommit_block=autocommit_block)
    bind = SimpleNamespace(execute=execute)
    fake_bind = bind
    fake_op = SimpleNamespace(
        get_context=lambda: context,
        get_bind=lambda: bind,
        drop_index=drop_index,
        create_index=create_index,
    )
    module["upgrade"].__globals__["op"] = fake_op

    module["upgrade"]()

    assert events == [
        (
            "drop",
            ("ix_compute_usage_attempt_views_month_user_billed", _TABLE, True, None),
        ),
        (
            "create",
            (
                "ix_compute_usage_attempt_views_month_user_billed",
                _TABLE,
                _EXPECTED_INDEXES[0][1],
            ),
        ),
        (
            "create",
            (
                "ix_compute_usage_attempt_views_month_user_estimate",
                _TABLE,
                _EXPECTED_INDEXES[1][1],
            ),
        ),
        (
            "create",
            (
                "ix_compute_usage_attempt_views_month_user_outcome",
                _TABLE,
                _EXPECTED_INDEXES[2][1],
            ),
        ),
        ("notify", _PUBLICATION),
    ]


def test_failed_concurrent_create_does_not_notify_zero_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure during concurrent creation must never wake Zero for a resync."""
    module = run_path(str(_MIGRATION))
    notified: list[str] = []

    @contextmanager
    def autocommit_block():
        """Minimal autocommit context."""
        yield

    def create_index(name: str, table: str, columns: list[Any], **kwargs: Any) -> None:
        """Fail on the second index build."""
        del table, columns, kwargs
        if name == "ix_compute_usage_attempt_views_month_user_estimate":
            raise RuntimeError("interrupted concurrent build")

    monkeypatch.setattr(
        zero_publication, "notify", lambda _conn, pub: notified.append(pub)
    )
    context = SimpleNamespace(as_sql=False, autocommit_block=autocommit_block)
    bind = SimpleNamespace(
        execute=lambda _stmt, _params: SimpleNamespace(scalar=lambda: None)
    )
    module["upgrade"].__globals__["op"] = SimpleNamespace(
        get_context=lambda: context,
        get_bind=lambda: bind,
        drop_index=lambda *_a, **_kw: None,
        create_index=create_index,
    )

    with pytest.raises(RuntimeError, match="interrupted concurrent build"):
        module["upgrade"]()
    assert notified == []


def test_downgrade_drops_in_reverse_order_and_notifies_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Downgrade drops the three indexes in reverse order and notifies once."""
    module = run_path(str(_MIGRATION))
    events: list[tuple[str, Any]] = []
    bind = object()

    monkeypatch.setattr(
        zero_publication,
        "notify",
        lambda connection, pub: events.append(("notify", (connection is bind, pub))),
    )
    module["downgrade"].__globals__["op"] = SimpleNamespace(
        get_context=lambda: SimpleNamespace(as_sql=False),
        get_bind=lambda: bind,
        drop_index=lambda name, **kw: events.append(
            (
                "drop",
                (
                    name,
                    kw["table_name"],
                    kw.get("postgresql_concurrently") is True,
                    kw.get("if_exists"),
                ),
            )
        ),
    )

    module["downgrade"]()

    assert events == [
        (
            "drop",
            ("ix_compute_usage_attempt_views_month_user_outcome", _TABLE, False, True),
        ),
        (
            "drop",
            ("ix_compute_usage_attempt_views_month_user_estimate", _TABLE, False, True),
        ),
        (
            "drop",
            ("ix_compute_usage_attempt_views_month_user_billed", _TABLE, False, True),
        ),
        ("notify", (True, _PUBLICATION)),
    ]


def test_offline_sql_upgrade_and_downgrade_emit_expected_postgresql_ddl() -> None:
    """Offline SQL emits concurrent creates and reverse drops without live calls."""
    module = run_path(str(_MIGRATION))

    up_buf = io.StringIO()
    up_ctx = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": up_buf}
    )
    with Operations.context(up_ctx):
        module["upgrade"]()
    up_sql = up_buf.getvalue()
    for name, cols in _EXPECTED_INDEXES:
        expected = (
            f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} "
            f"ON {_TABLE} ({', '.join(cols)});"
        )
        assert expected in up_sql

    down_buf = io.StringIO()
    down_ctx = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": down_buf}
    )
    with Operations.context(down_ctx):
        module["downgrade"]()
    down_sql = [
        line.strip() for line in down_buf.getvalue().splitlines() if line.strip()
    ]
    assert down_sql == [
        f"DROP INDEX IF EXISTS {name};" for name, _ in reversed(_EXPECTED_INDEXES)
    ]
