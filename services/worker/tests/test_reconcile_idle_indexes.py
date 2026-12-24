"""Mocked <1s tests: the reconcile's two idle reads stay within their indexes."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, cast

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import operators, visitors
from sqlalchemy.sql.elements import BooleanClauseList

from ge_api.db.tables import JobSubmission, RunGroupTask
from ge_worker.human_reviews import prepare_reviews
from ge_worker.metering import close_terminal_attempts


class _NoRows:
    """A result holding no rows."""

    def all(self) -> list[Any]:
        """No rows, so each read returns before writing."""
        return []


class _Recorder:
    """A session that records each statement it is given and finds nothing."""

    def __init__(self) -> None:
        """Start with no statements."""
        self.statements: list[Any] = []

    async def execute(self, stmt: Any, *_args: Any, **_kwargs: Any) -> _NoRows:
        """Record *stmt*."""
        self.statements.append(stmt)
        return _NoRows()

    async def scalars(self, stmt: Any, *_args: Any, **_kwargs: Any) -> _NoRows:
        """Record *stmt*."""
        self.statements.append(stmt)
        return _NoRows()


def _conjuncts(clause: Any) -> list[Any]:
    """The AND-ed terms of *clause*, nested ANDs flattened and subqueries left whole."""
    if isinstance(clause, BooleanClauseList) and clause.operator is operators.and_:
        return [term for part in clause.clauses for term in _conjuncts(part)]
    return [clause]


def _index(model: Any, name: str) -> sa.Index:
    """The index *name* declared on *model*'s table."""
    return next(index for index in model.__table__.indexes if index.name == name)


@pytest.mark.asyncio
@pytest.mark.usefixtures("busy_reconcile")
async def test_review_sweep_filter_is_the_reviewed_index_predicate() -> None:
    """The repair sweep's filter is the partial index's predicate, so the planner can
    read the few reviewed rows instead of the whole table."""
    recorder = _Recorder()

    @asynccontextmanager
    async def sessions():
        """Yield the recording session."""
        yield recorder

    prepared = await prepare_reviews(
        cast(Any, sessions), cast(Any, None), cast(Any, None), deployment="prod"
    )

    assert prepared == 0
    index = _index(RunGroupTask, "ix_run_group_tasks_reviewed")
    assert [column.name for column in index.columns] == ["task_id"]
    predicate = str(index.dialect_options["postgresql"]["where"])
    sweep = next(
        stmt
        for query in recorder.statements
        for node in visitors.iterate(query)
        if isinstance(node, sa.CTE) and isinstance(node.element, sa.Select)
        for stmt in [node.element]
        if "FOR UPDATE OF run_group_tasks"
        in str(stmt.compile(dialect=postgresql.dialect()))
    )
    conjuncts = [
        str(clause.compile(dialect=postgresql.dialect())).removeprefix(
            "run_group_tasks."
        )
        for clause in _conjuncts(sweep.whereclause)
    ]
    assert predicate in conjuncts


@pytest.mark.asyncio
async def test_idle_usage_close_reads_only_pending_jobs() -> None:
    """An idle recovery consults the pending-job index without reading either book."""
    recorder = _Recorder()

    closed = await close_terminal_attempts(
        cast(Any, recorder), cast(Any, None), datetime.now(UTC)
    )

    assert closed == (0, 0)
    (read,) = recorder.statements
    assert {
        element.name
        for element in visitors.iterate(read)
        if isinstance(element, sa.Table)
    } == {"job_submissions"}
    index = _index(JobSubmission, "ix_job_submissions_usage_close_pending")
    assert [column.name for column in index.columns] == ["job_id"]
    predicate = str(read.whereclause).removeprefix("job_submissions.")
    assert predicate == str(index.dialect_options["postgresql"]["where"])
    assert str(read.compile(dialect=postgresql.dialect())).endswith(
        "FOR NO KEY UPDATE SKIP LOCKED"
    )
