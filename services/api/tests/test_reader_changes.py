"""A committed change reaches each benchmark whose ordinary readers' answer it can move,
by current state and the stored answer's dependencies, as debt acknowledged by exact id
(STA-878c)."""

from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.services import reader_changes
from ge_api.services.analyze_rebuild import RebuildPass
from ge_api.services.reader_changes import drain_reader_asks, store_reader_debt

A, B, C = uuid4(), uuid4(), uuid4()
G1, G2 = uuid4(), uuid4()


class Result:
    """The rows a recorded statement returns, as the driver gives them."""

    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        """Hold *rows*."""
        self._rows = rows

    def all(self) -> list[tuple[Any, ...]]:
        """Every row."""
        return list(self._rows)

    def __iter__(self) -> Any:
        """Iterate the rows."""
        return iter(self._rows)


class Recording:
    """A session that records each statement with its binds and transaction edges, and
    answers a SELECT with the rows given for its first table."""

    def __init__(self, rows: dict[str, list[tuple[Any, ...]]]) -> None:
        """Answer each table's SELECT with *rows*."""
        self.rows = rows
        self.log: list[tuple[str, Any, Any]] = []

    async def execute(self, statement: Any, params: Any = None) -> Result:
        """Record *statement*; a SELECT gets its first table's rows."""
        self.log.append(("statement", statement, params))
        if isinstance(statement, sa.Select):
            [first, *_] = statement.get_final_froms()
            return Result(self.rows.get(getattr(first, "name", ""), []))
        return Result([])

    @asynccontextmanager
    async def begin(self) -> Any:
        """Record the transaction's commit, or its rollback when the body raises."""
        self.log.append(("begin", None, None))
        try:
            yield self
        except BaseException:
            self.log.append(("rollback", None, None))
            raise
        self.log.append(("commit", None, None))

    def statements(self, kind: type) -> list[tuple[Any, Any]]:
        """Each recorded statement of *kind* with its binds."""
        return [(s, p) for event, s, p in self.log if isinstance(s, kind)]


def _factory(session: Recording) -> Any:
    """A sessionmaker handing out *session*."""

    @asynccontextmanager
    async def opened() -> Any:
        """Open *session*."""
        yield session

    return opened


def _binds(statement: Any) -> dict[str, Any]:
    """*statement*'s bound values, compiled as PostgreSQL runs it."""
    return statement.compile(dialect=postgresql.dialect()).params


def _target(statement: Any) -> str:
    """The table a DML statement writes."""
    return statement.table.name


def _ask(ask_id: int, **keys: Any) -> tuple[Any, ...]:
    """One `reader_change_asks` row as the router selects it."""
    return (
        ask_id,
        keys.get("benchmark_ids"),
        keys.get("group_ids"),
        keys.get("family_orgs"),
        keys.get("family_names"),
        keys.get("digests"),
        keys.get("everything", False),
    )


@pytest.fixture
def rebuilds(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """The rebuild asks the router makes, in place of the post-commit start."""
    asked = Mock()
    monkeypatch.setattr(reader_changes, "request_rebuilds", asked)
    monkeypatch.setattr(reader_changes, "returned_parents", AsyncMock(return_value={}))
    monkeypatch.setattr(reader_changes, "_holdings", AsyncMock(return_value={}))
    return asked


async def test_a_membership_move_dirties_both_ends(
    rebuilds: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A launch row moved from G1 (A's, known only from A's stored answer) to G2 (B's
    now) leaves debt on A and B; each drain acknowledges exactly the asks it read."""
    # First drain: only ask 2, for C, is visible.
    first = Recording({"reader_change_asks": [_ask(2, benchmark_ids=[C])]})
    assert await drain_reader_asks(_factory(first)) == (True, False)
    [(insert, debts)] = first.statements(sa.Insert)
    [(delete, _)] = first.statements(sa.Delete)
    assert _target(insert) == "reader_change_debts"
    assert [(row["benchmark_id"], row["ask_id"]) for row in debts] == [(C, 2)]
    assert _target(delete) == "reader_change_asks"
    assert list(_binds(delete).values()) == [[2]]
    order = [s for _, s, _ in first.log if isinstance(s, sa.Insert | sa.Delete)]
    assert order == [insert, delete]
    assert [event for event, _, _ in first.log][-1] == "commit"
    rebuilds.assert_called_once()
    assert set(rebuilds.call_args.args[1]) == {("benchmark", C)}

    # Second drain: ask 1 (the move) is visible; ask 3 commits after the read.
    second = Recording(
        {
            "reader_change_asks": [_ask(1, group_ids=[G1, G2])],
            "run_groups": [(G2, B)],
            "leaderboard_totals_audiences": [(A, [G1], []), (C, [], [])],
        }
    )
    rebuilds.reset_mock()
    assert await drain_reader_asks(_factory(second)) == (True, False)
    [(select, _)] = [
        (s, p)
        for s, p in second.statements(sa.Select)
        if s.get_final_froms()[0].name == "reader_change_asks"
    ]
    assert select.whereclause is None, "no watermark on the asks read"
    [(insert, debts)] = second.statements(sa.Insert)
    assert sorted((row["benchmark_id"], row["ask_id"]) for row in debts) == sorted(
        [(A, 1), (B, 1)]
    )
    [(delete, _)] = second.statements(sa.Delete)
    assert list(_binds(delete).values()) == [[1]]
    assert set(rebuilds.call_args.args[1]) == {("benchmark", A), ("benchmark", B)}

    # The reader step: a failed store keeps both debts; B's success acknowledges only
    # B's observed ask, never A's and never a range.
    monkeypatch.setattr(reader_changes, "lock_owners", AsyncMock())
    failing = Recording({"reader_change_debts": [(1, None, None)]})
    monkeypatch.setattr(
        reader_changes, "store_reader_totals", AsyncMock(side_effect=RuntimeError)
    )
    assert await store_reader_debt(_factory(failing), B) == RebuildPass(failed=True)
    assert failing.statements(sa.Delete) == []
    assert ("rollback", None, None) in failing.log

    stored = AsyncMock()
    monkeypatch.setattr(reader_changes, "store_reader_totals", stored)
    done = Recording({"reader_change_debts": [(1, None, None)]})
    assert await store_reader_debt(_factory(done), B) == RebuildPass()
    stored.assert_awaited_once_with(done, B, None)
    [(delete, _)] = done.statements(sa.Delete)
    assert _target(delete) == "reader_change_debts"
    assert sorted(map(str, _binds(delete).values())) == sorted([str(B), "[1]"])
