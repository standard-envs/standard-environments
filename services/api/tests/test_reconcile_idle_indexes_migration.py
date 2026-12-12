"""The idle-index migration builds the indexes the models declare."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from typing import Any

from ge_api.db.tables import RunGroupTask
from ge_api.db.tables.compute_usage import ComputeUsageAttempt

_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "versions"
    / "20261212_reconcile_idle_indexes.py"
)


def _declared(
    model: Any, name: str
) -> tuple[str, str, list[str], str | None, list[str]]:
    """The model's index *name*: name, table, keys, predicate and included columns."""
    index = {index.name: index for index in model.__table__.indexes}[name]
    options = index.dialect_options["postgresql"]
    where = options["where"]
    return (
        name,
        model.__tablename__,
        [column.name for column in index.columns],
        None if where is None else str(where),
        list(options["include"] or []),
    )


def test_migration_builds_the_declared_indexes_concurrently_without_dml() -> None:
    """Upgrade rebuilds an invalid index and creates both concurrently inside the
    autocommit block, as the models declare them; downgrade drops both."""
    assert not any(
        word in _MIGRATION.read_text().upper()
        for word in ("INSERT ", "UPDATE ", "DELETE ")
    )
    module = run_path(str(_MIGRATION))
    events: list[tuple[str, Any]] = []
    in_autocommit = False

    @contextmanager
    def autocommit_block():
        """Track the autocommit block, which concurrent DDL needs."""
        nonlocal in_autocommit
        in_autocommit = True
        try:
            yield
        finally:
            in_autocommit = False

    def validity(_stmt: Any, params: dict[str, str]) -> SimpleNamespace:
        """Report the review index invalid, as a failed concurrent build leaves it."""
        invalid = params["name"] == "ix_run_group_tasks_reviewed"
        return SimpleNamespace(scalar=lambda: False if invalid else None)

    def drop_index(name: str, **kwargs: Any) -> None:
        """Record a drop; a concurrent one must run in autocommit."""
        assert in_autocommit or not kwargs.get("postgresql_concurrently")
        events.append(("drop", name))

    def create_index(name: str, table: str, columns: list[str], **kwargs: Any) -> None:
        """Record a create, which must be concurrent, idempotent and in autocommit."""
        assert in_autocommit
        assert kwargs["postgresql_concurrently"] is True
        assert kwargs["if_not_exists"] is True
        where = kwargs.get("postgresql_where")
        events.append(
            (
                "create",
                (
                    name,
                    table,
                    list(columns),
                    None if where is None else str(where),
                    list(kwargs.get("postgresql_include", [])),
                ),
            )
        )

    context = SimpleNamespace(as_sql=False, autocommit_block=autocommit_block)
    fake_op = SimpleNamespace(
        get_context=lambda: context,
        get_bind=lambda: SimpleNamespace(execute=validity),
        drop_index=drop_index,
        create_index=create_index,
    )
    module["upgrade"].__globals__["op"] = fake_op

    module["upgrade"]()

    assert events == [
        ("drop", "ix_run_group_tasks_reviewed"),
        ("create", _declared(RunGroupTask, "ix_run_group_tasks_reviewed")),
        (
            "create",
            _declared(ComputeUsageAttempt, "ix_compute_usage_attempts_kind_attempt"),
        ),
    ]
    events.clear()
    module["downgrade"]()
    assert events == [
        ("drop", "ix_compute_usage_attempts_kind_attempt"),
        ("drop", "ix_run_group_tasks_reviewed"),
    ]
