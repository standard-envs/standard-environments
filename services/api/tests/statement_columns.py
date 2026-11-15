"""The model tables and columns a read's statements name, for the guards that tie a
registry of watched facts to the read it serves."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import sqlalchemy as sa

from ge_api.db.base import Base

#: `table.column`, an alias numbered by SQLAlchemy (`trials_1`) read as its table.
COLUMN = re.compile(r"\b([a-z_]+?)(?:_\d+)?\.([a-z_]+)\b")
#: A select-list item that only returns a column, as an entity load sends each one.
_RETURNED = re.compile(r"\s*[a-z_]+?(?:_\d+)?\.[a-z_]+(?:\s+AS\s+\w+)?\s*")
_WORD = re.compile(r"\b(SELECT|FROM)\b")


@dataclass
class StatementColumns:
    """Every model table and column the statements name, and the columns they use
    outside a returned select-list item: in a join, filter, order or expression."""

    named: dict[str, set[str]] = field(default_factory=dict)
    used: dict[str, set[str]] = field(default_factory=dict)


def _depths(statement: str) -> list[int]:
    """Each character's parenthesis depth, with quoted text left at its own depth."""
    depths, depth, quoted = [], 0, False
    for character in statement:
        if character == "'":
            quoted = not quoted
        elif not quoted and character == "(":
            depth += 1
        elif not quoted and character == ")":
            depth -= 1
        depths.append(depth)
    return depths


def _filters(statement: str) -> str:
    """*statement* without its outermost select list's returned-column items."""
    depths = _depths(statement)
    start = None
    for match in _WORD.finditer(statement):
        if depths[match.start()] != 0:
            continue
        if match.group(1) == "SELECT":
            start = match.end()
        elif start is not None:
            items, begin = [], start
            for index in range(start, match.start()):
                if statement[index] == "," and depths[index] == 0:
                    items.append(statement[begin:index])
                    begin = index + 1
            items.append(statement[begin : match.start()])
            kept = [item for item in items if not _RETURNED.fullmatch(item)]
            return statement[:start] + ",".join(kept) + statement[match.start() :]
    return statement


def _tally(text: str, into: dict[str, set[str]]) -> None:
    """Add the model tables and columns *text* names to *into*."""
    known = set(Base.metadata.tables)
    for table, column in COLUMN.findall(text):
        if table in known:
            into.setdefault(table, set()).add(column)


async def statement_columns(
    session, read: Callable[[], Awaitable[object]]
) -> StatementColumns:
    """What the statements *read* sends on *session*'s connection name and use."""
    statements: list[str] = []
    connection = (await session.connection()).sync_connection

    def capture(_conn, _cursor, statement, _params, _context, _many):
        """Keep each statement the read sends."""
        statements.append(statement)

    sa.event.listen(connection, "before_cursor_execute", capture)
    try:
        await read()
    finally:
        sa.event.remove(connection, "before_cursor_execute", capture)
    columns = StatementColumns()
    for statement in statements:
        _tally(statement, columns.named)
        _tally(_filters(statement), columns.used)
    return columns
