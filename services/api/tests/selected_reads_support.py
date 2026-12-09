"""A fake session for service unit tests that answers each statement by what it selects
or writes, so a harmless reorder of reads breaks no test."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import datetime
from operator import itemgetter
from typing import Any

import sqlalchemy as sa

# Review finding shown invalid in part: `Session` and `Result` are the API tests' one
# queued session fake, and since `flush` keys any table's defaulted keys nothing in them
# is benchmark-specific. Moved to another module they would be shared just the same, so
# only the module's name would change.
from custom_benchmarks_unit_support import Result, Scalars, Session
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm.evaluator import UnevaluatableError, _EvaluatorCompiler
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import CollectionAggregate


def bound(statement: Any) -> list[Any]:
    """The values a statement binds, which a test reads instead of its SQL text."""
    query = sa.select(statement) if isinstance(statement, sa.CTE) else statement
    return list(query.compile(dialect=postgresql.dialect()).params.values())


class _Judge(_EvaluatorCompiler):
    """SQLAlchemy's own evaluator over rows keyed by the table or alias each was read
    from, so a column reads its own table's row; a clause it cannot judge raises."""

    def __init__(self, tables: Iterable[Any], now: datetime | None) -> None:
        """Judge columns of *tables* only, with `now()` fixed at *now*."""
        super().__init__()
        self.tables = set(tables)
        self.now = now

    def visit_column(self, clause: Any) -> Any:
        """The column's value in the row read from its table."""
        table = clause.table
        if table not in self.tables or isinstance(table, sa.Subquery):
            raise UnevaluatableError(f"no row here holds {clause}")

        def value(rows: dict[Any, Any]) -> Any:
            """The attribute the row's class maps the column to."""
            row = rows[table]
            mapper = sa.inspect(type(row))
            column = mapper.local_table.c[clause.key]
            return getattr(row, mapper.get_property_by_column(column).key)

        return value

    def visit_label(self, clause: Any) -> Any:
        """The value a label names."""
        return self.process(clause.element)

    def visit_tuple(self, clause: Any) -> Any:
        """Refused: one NULL column would leave the whole tuple unknown, unlike SQL."""
        raise UnevaluatableError(f"cannot judge {clause}")

    def visit_function(self, clause: Any) -> Any:
        """`now()` by the test's clock, and `lower()`."""
        if clause.name == "now" and self.now is not None:
            return lambda _rows: self.now
        if clause.name != "lower":
            raise UnevaluatableError(f"cannot judge {clause}")
        (text,) = map(self.process, clause.clauses)
        return lambda rows: None if (found := text(rows)) is None else found.lower()

    def visit_binary(self, clause: Any) -> Any:
        """`= ANY(array)` by the list it binds; other list comparisons fail."""
        right = clause.right
        if not isinstance(right, CollectionAggregate):
            return super().visit_binary(clause)
        assert clause.operator is operators.eq and right.operator is operators.any_op, (
            f"only `= ANY(array)` reads as list membership, not {clause}"
        )
        (listed,) = right.compile().params.values()
        left = self.process(clause.left)
        return self.visit_in_op_binary_op(None, left, lambda _rows: listed, clause)

    def visit_and_clauselist_op(self, _operator: Any, parts: Any, _clause: Any) -> Any:
        """False when any part is, as SQL's AND, though an earlier part is NULL."""

        def holds(rows: dict[Any, Any]) -> bool | None:
            """The parts' AND over one row."""
            values = [part(rows) for part in parts]
            if any(value is not None and not value for value in values):
                return False
            return None if None in values else True

        return holds

    def visit_in_op_binary_op(
        self, _operator: Any, left: Any, right: Any, _clause: Any
    ) -> Any:
        """List membership as SQL's IN: NULL where a NULL leaves it unknown."""

        def member(rows: dict[Any, Any]) -> bool | None:
            """Whether the row's value is in the list."""
            value, listed = left(rows), right(rows)
            if value is not None and value in listed:
                return True
            unknown = listed and (value is None or None in listed)
            return None if unknown else False

        return member

    def visit_not_in_op_binary_op(
        self, operator: Any, left: Any, right: Any, clause: Any
    ) -> Any:
        """IN's opposite, NULL where IN is."""
        member = self.visit_in_op_binary_op(operator, left, right, clause)
        return lambda rows: None if (found := member(rows)) is None else not found

    visit_add_binary_op = _EvaluatorCompiler._straight_evaluate
    visit_sub_binary_op = _EvaluatorCompiler._straight_evaluate
    visit_is_distinct_from_binary_op = _EvaluatorCompiler.visit_is_not_binary_op
    visit_is_not_distinct_from_binary_op = _EvaluatorCompiler.visit_is_binary_op


def passes(row: Any, statement: Any, *, now: datetime | None = None) -> bool:
    """Whether *row*, or a tuple of rows from different tables, passes *statement*'s
    filter, each condition judged on the row whose table owns it."""
    rows = row if isinstance(row, tuple) else (row,)
    held = {type(one).__table__: one for one in rows}
    if len(held) != len(rows):
        raise UnevaluatableError("two rows of one table: use selected_rows")
    where = statement.whereclause
    return where is None or bool(_Judge(held, now).process(where)(held))


def _joined(source: Any, stored: Sequence[Any], now: datetime | None) -> Any:
    """The tables *source* reads, and each combination of their rows its joins keep."""
    if isinstance(source, sa.Subquery):
        rows = selected_rows(source.element, stored, now=now)
        return [source], [{source: row} for row in rows]
    if isinstance(source, sa.Join) and not (source.isouter or source.full):
        left, left_rows = _joined(source.left, stored, now)
        right, right_rows = _joined(source.right, stored, now)
        meets = _Judge([*left, *right], now).process(source.onclause)
        pairs = (one | other for one in left_rows for other in right_rows)
        return [*left, *right], [pair for pair in pairs if meets(pair)]
    table = source.element if isinstance(source, sa.Alias) else source
    if not isinstance(table, sa.Table):
        raise UnevaluatableError(f"cannot read rows from {source}")
    return [source], [{source: row} for row in stored if type(row).__table__ in {table}]


def _ordered(rows: list[Any], clause: Any, judge: _Judge) -> list[Any]:
    """*rows* by one ORDER BY clause, NULLs where PostgreSQL puts them."""
    descending, nulls_first = False, None
    while getattr(clause, "modifier", None) is not None:
        if clause.modifier in (operators.nulls_first_op, operators.nulls_last_op):
            nulls_first = clause.modifier is operators.nulls_first_op
        else:
            descending = clause.modifier is operators.desc_op
        clause = clause.element
    value = judge.process(clause)
    nulls = [row for row in rows if value(row) is None]
    valued = [row for row in rows if value(row) is not None]
    valued.sort(key=value, reverse=descending)
    leads = descending if nulls_first is None else nulls_first
    return nulls + valued if leads else valued + nulls


def _reader(selected: Any, judge: _Judge) -> Any:
    """Reads one selected entity or column out of the joined rows."""
    entity = sa.inspect(selected, raiseerr=False)
    if getattr(entity, "is_mapper", False) or getattr(
        entity, "is_aliased_class", False
    ):
        return itemgetter(entity.selectable)
    return judge.process(selected.expression)


def selected_rows(
    statement: Any, stored: Sequence[Any], *, now: datetime | None = None
) -> list[tuple[Any, ...]]:
    """The rows *statement* returns from *stored*, as the database would: its joins,
    filter, order, window and selected columns. What it cannot judge raises."""
    windowed = (statement._limit_clause, statement._offset_clause)
    if isinstance(statement, sa.CompoundSelect):
        keyword = statement.keyword.value
        if (
            keyword not in ("UNION", "UNION ALL")
            or statement._order_by_clauses
            or any(clause is not None for clause in windowed)
            or statement._fetch_clause is not None
        ):
            raise UnevaluatableError(f"cannot judge {statement}")
        found = [
            row
            for branch in statement.selects
            for row in selected_rows(branch, stored, now=now)
        ]
        if keyword == "UNION ALL":
            return found
        return [row for at, row in enumerate(found) if row not in found[:at]]
    sources = statement.get_final_froms()
    if (
        len(sources) != 1
        or statement._distinct
        or statement._group_by_clauses
        or statement._having_criteria
        or statement._fetch_clause is not None
    ):
        raise UnevaluatableError(f"cannot judge {statement}")
    tables, rows = _joined(sources[0], stored, now)
    judge = _Judge(tables, now)
    if statement.whereclause is not None:
        keeps = judge.process(statement.whereclause)
        rows = [row for row in rows if keeps(row)]
    selected = [column["expr"] for column in statement.column_descriptions]
    if len(selected) == 1 and str(selected[0]) == "count(*)":
        rows, readers = [(len(rows),)], [itemgetter(0)]
    else:
        readers = [_reader(column, judge) for column in selected]
    for clause in reversed(statement._order_by_clauses):
        rows = _ordered(rows, clause, judge)
    limit, start = (
        None if clause is None else judge.process(clause)(None) for clause in windowed
    )
    start = start or 0
    rows = rows[start : None if limit is None else start + limit]
    return [tuple(read(row) for read in readers) for row in rows]


def asked(statement: Any) -> tuple[tuple[str, ...], list[dict[str, Any]]]:
    """What *statement* asks: a read's selected names, or a write's kind and table, with
    the columns its rows return."""
    if hasattr(statement, "column_descriptions"):
        selected = statement.column_descriptions
        return tuple(column["name"] for column in selected), selected
    kind = type(statement).__name__.lower()
    return (kind, statement.entity_description["name"]), (
        statement.returning_column_descriptions
    )


class Reads(Session):
    """The fake session answering each statement by what it asks, in order among those
    asking the same; each queued row holds one value of each returned kind."""

    def __init__(
        self, answers: dict[tuple[str, ...], list[Any]], **queues: Any
    ) -> None:
        """Queue *answers* by what a statement asks; *queues* are the base session's.
        An answer is rows, a `Result` with a rowcount, or a `scalar`/`scalars` value."""
        super().__init__(**queues)
        self.answers = {key: list(batches) for key, batches in answers.items()}
        self.asked: defaultdict[tuple[str, ...], list[Any]] = defaultdict(list)
        #: Each commit and rollback, in order with what a test's seams record here.
        self.log: list[Any] = []

    async def commit(self) -> None:
        """Record a commit in `log`."""
        self.log.append("commit")

    async def rollback(self) -> None:
        """Record a rollback in `log`."""
        self.log.append("rollback")

    # Review finding shown invalid: an unqueued read gets no rows and a leftover answer
    # fails nothing. Requiring every read would pin the query plan, not the result
    # (STA-264). A dropped read still fails the asserts on what it would have returned.
    async def execute(self, statement: Any, *_args: object) -> Result:
        """The next answer queued for what *statement* asks (no rows when none is),
        keeping *statement* in `asked`."""
        key, selected = asked(statement)
        self.asked[key].append(statement)
        batches = self.answers.get(key, [])
        answer = batches.pop(0) if batches else []
        result = answer if isinstance(answer, Result) else Result(answer)
        for row in result.rows:
            for value, column in zip(row, selected, strict=True):
                if isinstance(column["type"], type):
                    assert isinstance(value, column["type"])
        return result

    # Review finding shown invalid: an unkeyed read takes the shared queue, which
    # test_campaign_expiry fills with `scalar=`, and an unqueued one reads None like the
    # base session, as `execute` gives no rows (STA-264). A wrong or missing answer
    # still fails the asserts on what the code under test returns.
    async def scalar(self, statement: Any) -> Any:
        """The value queued for what *statement* asks, else the base queue's next,
        keeping *statement* in `asked`."""
        key, selected = asked(statement)
        self.asked[key].append(statement)
        if not self.answers.get(key):
            return await super().scalar(statement)
        value = self.answers[key].pop(0)
        # Review finding shown invalid: SQLAlchemy 2.0's `scalar()` raises
        # ResourceClosedError on a write with no RETURNING, so an answer queued for one
        # is a broken test, and the IndexError below fails it as it should.
        if value is not None and isinstance(selected[0]["type"], type):
            assert isinstance(value, selected[0]["type"])
        return value

    async def scalars(self, statement: Any) -> Scalars:
        """The values queued for what *statement* asks, else the base queue's next
        batch, keeping *statement* in `asked`."""
        key, selected = asked(statement)
        self.asked[key].append(statement)
        if not self.answers.get(key):
            return await super().scalars(statement)
        values = self.answers[key].pop(0)
        if isinstance(selected[0]["type"], type):
            for value in values:
                assert isinstance(value, selected[0]["type"])
        return Scalars(values)
