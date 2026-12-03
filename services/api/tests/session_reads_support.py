"""A session fake that answers each read by what it selects, shared by the test files
that stand a mock in for the database session."""

from __future__ import annotations

import copy
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import sqlalchemy as sa


class Rows(list):
    """Rows an `execute` returns: iterable, with `.all()` for callers that use it."""

    def all(self) -> list[Any]:
        """The rows as a plain list."""
        return list(self)


class Savepoint:
    """One `begin_nested` call's async context; its `rollback` mock also restores the
    tracked rows to how they stood when it opened."""

    def __init__(self, tracked: Sequence[Any] = ()) -> None:
        """Track *tracked*, with a rollback no one has awaited."""
        self.tracked = tracked
        self.opened: list[tuple[Any, dict[str, Any]]] = []
        self.rollback = AsyncMock(side_effect=self._restore)

    async def __aenter__(self) -> Savepoint:
        """Open the savepoint, noting each tracked row's columns, and hand it over."""
        self.opened = [
            (
                row,
                {
                    column.key: copy.deepcopy(getattr(row, column.key))
                    for column in sa.inspect(row).mapper.column_attrs
                },
            )
            for row in self.tracked
        ]
        return self

    async def __aexit__(self, *_: Any) -> None:
        """Close the savepoint without touching its rollback count."""

    async def _restore(self) -> None:
        """Set each tracked row's columns back to the values noted at the open."""
        for row, columns in self.opened:
            for key, value in columns.items():
                setattr(row, key, value)


def _column(statement: Any) -> str:
    """The "table.column" a select reads, or just the table for a whole-row select."""
    entity = statement.column_descriptions[0]["expr"]
    if isinstance(entity, type):
        return cast(Any, entity).__tablename__
    return str(next(iter(statement.selected_columns)))


def _db(
    *,
    scalar: dict[str, Any] | None = None,
    scalars: dict[str, Any] | None = None,
    get: dict[Any, Any] | None = None,
    chain: list[Any] | None = None,
    executes: dict[str, Any] | None = None,
    tracked: Sequence[Any] = (),
) -> Any:
    """A session answering each read by what it selects ("table.column", or the table
    for a whole row), not by read order; `execute` reads `executes`, else `chain`."""
    # The where clauses (`_live_name_clause`, the trial, share, campaign and backfill
    # `job_id`, `after`, `limit` and label predicates) stay unpinned: pinning them needs
    # a database test (CLAUDE.md Tests 5) or a SQL-text assert (STA-264 brief), both
    # barred. An unlisted column raises KeyError.
    answers, many, loaded = scalar or {}, scalars or {}, get or {}

    async def one(statement: Any) -> Any:
        """The value a single-column read finds."""
        return answers[_column(statement)]

    async def rows(statement: Any) -> Any:
        """The values a column read returns."""
        return list(many[_column(statement)])

    async def load(model: Any, key: Any = None, *_: Any, **__: Any) -> Any:
        """The row a primary-key load finds: the model's one row, or, when its entry is
        a dict, the row under *key* (None when absent, as a real load)."""
        row = loaded[model]
        return row.get(key) if isinstance(row, dict) else row

    async def run(statement: Any, *_: Any, **__: Any) -> Any:
        """The rows `executes` holds for the statement's first column, or `chain`
        when `executes` is unset."""
        if executes is None:
            return Rows(chain or [])
        return Rows(executes[_column(statement)])

    savepoints: list[Savepoint] = []

    def begin() -> Savepoint:
        """A new savepoint over the `tracked` rows, kept in `savepoints` as opened."""
        savepoints.append(Savepoint(tracked))
        return savepoints[-1]

    return SimpleNamespace(
        scalar=AsyncMock(side_effect=one),
        scalars=AsyncMock(side_effect=rows),
        get=AsyncMock(side_effect=load),
        execute=AsyncMock(side_effect=run),
        begin_nested=Mock(side_effect=begin),
        savepoints=savepoints,
        add=Mock(),
        close=AsyncMock(),
        commit=AsyncMock(),
        flush=AsyncMock(),
        refresh=AsyncMock(),
    )
