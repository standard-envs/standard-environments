"""The model tables and columns a read's statements name, for the guards that tie a
registry of watched facts to the read it serves."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import cache
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import (
    ColumnProperty,
    Mapper,
    ORMExecuteState,
    QueryContext,
    defaultload,
    defer,
    object_mapper,
)

from ge_api.db.base import Base

#: `table.column`, an alias numbered by SQLAlchemy (`trials_1`) read as its table.
COLUMN = re.compile(r"\b([a-z_]+?)(?:_\d+)?\.([a-z_]+)\b")
#: A select-list item that only returns a column: its alias, table and column.
_RETURNED = re.compile(r"\s*(([a-z_]+?)(?:_\d+)?)\.([a-z_]+)(?:\s+AS\s+\w+)?\s*")
_WORD = re.compile(r"\b(SELECT|FROM)\b")
#: The `DISTINCT [ON (...)]` that leads a select list's first item.
_DISTINCT = re.compile(r"^\s*DISTINCT\b(?:\s+ON\s*\([^()]*\))?")


@dataclass
class StatementColumns:
    """Every model table and column the statements name, and the columns they use: in
    a join, filter, order or expression, or returned by a narrower projection."""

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


@cache
def _loaded(table: str) -> frozenset[str]:
    """The columns an entity load of *table* returns: each one its mapper does not
    defer, or none for a table no model maps."""
    for mapper in Base.registry.mappers:
        if mapper.local_table.name == table:
            props = mapper.column_attrs
            return frozenset(p.columns[0].name for p in props if not p.deferred)
    return frozenset()


def _whole(items: list[str]) -> set[str]:
    """The aliases whose every loaded column the select list *items* return as is."""
    returned: dict[tuple[str, str], set[str]] = {}
    for item in items:
        if match := _RETURNED.fullmatch(_DISTINCT.sub("", item)):
            returned.setdefault((match[1], match[2]), set()).add(match[3])
    return {
        alias
        for (alias, table), columns in returned.items()
        if _loaded(table) and columns >= _loaded(table)
    }


def _filters(statement: str) -> str:
    """*statement* without the outermost select list's items that return a column of a
    row loaded whole; a narrower projection's columns stay, since the read uses them."""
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
            whole = _whole(items)
            kept = [
                item
                for item in items
                if not (found := _RETURNED.fullmatch(item))
                or found.group(1) not in whole
            ]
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


#: The error a deferred, raising attribute gives on access, or on a load that asks
#: for it again (a refresh, an undefer): its class and key.
_RAISED = re.compile(
    r"'(\w+)\.(\w+)' is not available due to raiseload=True"
    r"|Loader strategies for ORM Path\[.* -> (\w+)\.(\w+)\] conflict"
)


def _unplaced(
    mapper: Mapper[Any], places: Mapping[str, set[str]]
) -> list[ColumnProperty[Any]]:
    """*mapper*'s column attributes with no place: not in *places*, not a primary key,
    and not on a table whose place is `row`."""
    placed = places.get(mapper.tables[0].name, set())
    if "row" in placed:
        return []
    return [
        prop
        for prop in mapper.column_attrs
        if prop.columns[0].name not in placed and not prop.columns[0].primary_key
    ]


def _defers(
    entity: Any, places: Mapping[str, set[str]], seen: frozenset[Mapper[Any]]
) -> list[Any]:
    """Options deferring, raising, *entity*'s unplaced columns and, through each
    relationship it loads eagerly, those of the rows that load returns."""
    mapper = sa.inspect(entity).mapper
    options: list[Any] = [
        defer(getattr(entity, prop.key), raiseload=True)
        for prop in _unplaced(mapper, places)
    ]
    for relation in mapper.relationships:
        if relation.lazy in ("selectin", "joined") and relation.mapper not in seen:
            inner = _defers(relation.mapper.class_, places, seen | {mapper})
            if inner:
                options.append(
                    defaultload(getattr(entity, relation.key)).options(*inner)
                )
    return options


@contextmanager
def raising_unplaced(session, places: Mapping[str, set[str]]) -> Iterator[None]:
    """Run the block with each entity *session* loads deferring its unplaced columns,
    raising on access, and fail naming any unplaced column read or loaded."""

    def defer_unplaced(state: ORMExecuteState) -> None:
        """Defer, raising, the unplaced columns of each entity this select returns."""
        if not state.is_select or not isinstance(state.statement, sa.Select):
            return
        options = [
            option
            for found in state.statement.column_descriptions
            if (entity := found.get("entity")) is not None and found["expr"] is entity
            for option in _defers(entity, places, frozenset())
        ]
        if options:
            state.statement = state.statement.options(*options)

    escaped: set[str] = set()

    def note_escaped(row: object, context: QueryContext, *_: object) -> None:
        """Note each unplaced column a load the options missed filled in."""
        if context.session is session.sync_session:
            loaded, mapper = vars(row), object_mapper(row)
            escaped.update(
                f"{mapper.tables[0].name}.{prop.columns[0].name}"
                for prop in _unplaced(mapper, places)
                if prop.key in loaded
            )

    sa.event.listen(session.sync_session, "do_orm_execute", defer_unplaced)
    for event in ("load", "refresh"):
        sa.event.listen(Mapper, event, note_escaped)
    try:
        yield
    except sa.exc.InvalidRequestError as error:
        if not (raised := _RAISED.search(str(error))):
            raise
        name, key = [found for found in raised.groups() if found]
        mapper = next(m for m in Base.registry.mappers if m.class_.__name__ == name)
        column = mapper.column_attrs[key].columns[0].name
        raise AssertionError(f"read {mapper.local_table.name}.{column}") from error
    finally:
        sa.event.remove(session.sync_session, "do_orm_execute", defer_unplaced)
        for event in ("load", "refresh"):
            sa.event.remove(Mapper, event, note_escaped)
    # A joined eager load or a refresh fills a row past the options: it counts as read.
    assert sorted(escaped) == [], f"loaded with no place: {sorted(escaped)}"
