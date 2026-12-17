"""The totals writer_version index migration builds the declared index concurrently."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from typing import Any

from ge_api.db.tables.leaderboard_totals import LeaderboardTaskTotals

_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "versions"
    / "20261217_totals_writer_version_index.py"
)


def _declared(model: Any, name: str) -> tuple[str, str, list[str]]:
    """The model's index *name*: name, table, and key columns."""
    index = {index.name: index for index in model.__table__.indexes}[name]
    return name, model.__tablename__, [column.name for column in index.columns]


def test_migration_builds_writer_version_index_concurrently_without_dml() -> None:
    """Upgrade drops an invalid index and creates the index concurrently in autocommit;
    downgrade drops it transactionally when it exists."""
    module = run_path(str(_MIGRATION))
    events: list[tuple[str, Any]] = []
    in_autocommit = False

    @contextmanager
    def autocommit_block():
        """Track the autocommit block concurrent DDL needs."""
        nonlocal in_autocommit
        in_autocommit = True
        try:
            yield
        finally:
            in_autocommit = False

    def validity(stmt: Any, params: dict[str, str]) -> SimpleNamespace:
        """Allow only the catalog lookup and simulate an invalid leftover index."""
        assert str(stmt).startswith("SELECT indisvalid FROM pg_index ")
        assert params["name"] == "ix_leaderboard_task_totals_writer_version"
        return SimpleNamespace(scalar=lambda: False)

    def drop_index(name: str, **kwargs: Any) -> None:
        """Record a drop's table, concurrency flag, and if_exists flag."""
        concurrently = kwargs.get("postgresql_concurrently") is True
        assert in_autocommit or not concurrently
        events.append(
            (
                "drop",
                (name, kwargs["table_name"], concurrently, kwargs.get("if_exists")),
            )
        )

    def create_index(name: str, table: str, columns: list[str], **kwargs: Any) -> None:
        """Record a create, which must be concurrent, idempotent, and in autocommit."""
        assert in_autocommit
        assert kwargs["postgresql_concurrently"] is True
        assert kwargs["if_not_exists"] is True
        events.append(("create", (name, table, list(columns))))

    context = SimpleNamespace(as_sql=False, autocommit_block=autocommit_block)
    fake_op = SimpleNamespace(
        get_context=lambda: context,
        get_bind=lambda: SimpleNamespace(execute=validity),
        drop_index=drop_index,
        create_index=create_index,
    )
    module["upgrade"].__globals__["op"] = fake_op

    module["upgrade"]()

    table = LeaderboardTaskTotals.__tablename__
    idx = "ix_leaderboard_task_totals_writer_version"
    assert events == [
        ("drop", (idx, table, True, None)),
        ("create", _declared(LeaderboardTaskTotals, idx)),
    ]
    events.clear()
    module["downgrade"]()
    assert events == [("drop", (idx, table, False, True))]
