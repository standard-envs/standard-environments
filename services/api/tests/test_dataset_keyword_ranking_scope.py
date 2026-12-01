"""Regression tests for publication-scoped keyword ranking."""

from __future__ import annotations

from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BinaryExpression, BindParameter, ColumnElement
from sqlalchemy.sql.selectable import CTE, Select, Subquery

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    JobSubmission,
)
from ge_api.services import dataset_reads
from ge_api.services.dataset_filters import PublicationFilters


class _Rows:
    """Minimal result object returned by the mocked session."""

    def all(self) -> list[tuple[object, ...]]:
        """Return no ranked publications, so pagination needs no second query."""
        return []


class _Session:
    """Capture SQLAlchemy statements without connecting to a database."""

    # The mock checks keyword scoping. STA-68 records read-only PostgreSQL parity
    # for exact run counts and ranking under operator and contributor visibility.
    def __init__(self) -> None:
        """Initialize the captured statement list."""
        self.statements: list[sa.Executable] = []

    async def execute(self, statement: sa.Executable) -> _Rows:
        """Record a statement and return an empty fake result."""
        self.statements.append(statement)
        return _Rows()


def _walk(statement: object):
    """Walk an expression graph, expanding CTEs and subqueries to their selects."""
    pending = [statement]
    visited: set[int] = set()
    while pending:
        node = pending.pop()
        if id(node) in visited:
            continue
        visited.add(id(node))
        yield node
        if isinstance(node, (CTE, Subquery)):
            pending.append(node.element)
        get_children = getattr(node, "get_children", None)
        if get_children is not None:
            pending.extend(get_children())


def _shares_column(node: object, column: ColumnElement[object]) -> bool:
    """Whether an expression retains a base table column's lineage."""
    return isinstance(node, ColumnElement) and node.shares_lineage(column)


def _contains_column(statement: object, column: ColumnElement[object]) -> bool:
    """Whether a statement graph refers to a base table column."""
    return any(_shares_column(node, column) for node in _walk(statement))


def _projects_column(statement: Select, column: ColumnElement[object]) -> bool:
    """Whether a select projects a column or a proxy with its lineage."""
    return any(
        _shares_column(projected, column) for projected in statement.selected_columns
    )


def _contains_value(statement: object, value: object) -> bool:
    """Whether a SQLAlchemy bind carries a supplied scalar or expanding value."""
    for node in _walk(statement):
        if not isinstance(node, BindParameter):
            continue
        if node.value == value or (
            isinstance(node.value, (list, tuple, set)) and value in node.value
        ):
            return True
    return False


def _selects_membership_pins(statement: object) -> bool:
    """Whether a select projects task and publication IDs from memberships."""
    return any(
        isinstance(node, Select)
        and _projects_column(node, CanonicalDatasetTask.task_id)
        and _projects_column(node, CanonicalDatasetTask.dataset_id)
        for node in _walk(statement)
    )


def _has_keyword_scoped_membership(statement: object, publication_id: object) -> bool:
    """Whether membership pins depend on the keyword's matched publication."""
    return any(
        _selects_membership_pins(node)
        and _contains_column(node, CanonicalDatasetPublication.dataset_id)
        and _contains_value(node, publication_id)
        for node in _walk(statement)
        if isinstance(node, (Select, CTE, Subquery))
    )


def _is_scoped_job_gate(node: object, publication_id: object) -> bool:
    """Whether an eligible-job task predicate receives matched membership task IDs."""
    if not isinstance(node, BinaryExpression):
        return False
    return (
        node.operator is operators.in_op
        and _shares_column(node.left, JobSubmission.task_id)
        and _contains_column(node.right, CanonicalDatasetTask.task_id)
        and _has_keyword_scoped_membership(node.right, publication_id)
    )


@pytest.mark.asyncio
async def test_keyword_publication_scope_reaches_scored_run_eligibility(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A keyword's matched publications constrain the jobs counted for their ranking."""
    matched_publication_id = uuid4()
    filters = PublicationFilters(
        q="needle",
        search_tasks=True,
        text_counts={matched_publication_id: 1},
    )

    async def use_precomputed_matches(
        resolved: PublicationFilters,
    ) -> PublicationFilters:
        """Avoid loading the catalog search index in this SQL-shape unit test."""
        return resolved

    monkeypatch.setattr(dataset_reads, "with_text_counts", use_precomputed_matches)
    session = _Session()
    await dataset_reads.list_publications(
        session, None, limit=1, offset=0, filters=filters
    )

    assert len(session.statements) == 1
    ranked_publications = session.statements[0]
    scoped_job_gates = [
        node
        for node in _walk(ranked_publications)
        if _is_scoped_job_gate(node, matched_publication_id)
    ]

    assert scoped_job_gates, (
        "keyword-matched publication IDs must flow through publication memberships "
        "to JobSubmission.task_id eligibility before scored runs are counted"
    )
