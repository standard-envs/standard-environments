"""A fake session for service unit tests that answers each statement by what it selects
or writes, so a harmless reorder of reads breaks no test."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

import sqlalchemy as sa

# Review finding shown invalid in part: `Session` and `Result` are the API tests' one
# queued session fake, and since `flush` keys any table's defaulted keys nothing in them
# is benchmark-specific. Moved to another module they would be shared just the same, so
# only the module's name would change.
from custom_benchmarks_unit_support import Result, Scalars, Session
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm.evaluator import _EvaluatorCompiler
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BooleanClauseList, CollectionAggregate


def bound(statement: Any) -> list[Any]:
    """The values a statement binds, which a test reads instead of its SQL text."""
    query = sa.select(statement) if isinstance(statement, sa.CTE) else statement
    return list(query.compile(dialect=postgresql.dialect()).params.values())


def passes(row: Any, statement: Any) -> bool:
    """Whether *row* passes *statement*'s filter: `= ANY(array)` by the list it binds,
    each other condition by SQLAlchemy's own ORM evaluator; other list tests fail."""
    where = statement.whereclause
    if where is None:
        return True
    conditions = (
        where.clauses
        if isinstance(where, BooleanClauseList) and where.operator is operators.and_
        else [where]
    )
    for condition in conditions:
        right = getattr(condition, "right", None)
        if isinstance(right, CollectionAggregate):
            assert (
                condition.operator is operators.eq
                and right.operator is operators.any_op
            ), f"only `= ANY(array)` reads as list membership, not {condition}"
            (listed,) = right.compile().params.values()
            if getattr(row, condition.left.key) not in listed:
                return False
        elif not _EvaluatorCompiler(type(row)).process(condition)(row):
            return False
    return True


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
