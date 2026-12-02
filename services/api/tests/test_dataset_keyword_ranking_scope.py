"""Regression tests for publication-scoped keyword ranking."""

from __future__ import annotations

from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.sql.elements import BindParameter, ColumnElement
from sqlalchemy.sql.selectable import CTE, CompoundSelect, Select, Subquery

from ge_api.db.tables import (
    CanonicalDatasetTask,
    RunListKey,
)
from ge_api.services import dataset_reads
from ge_api.services.dataset_filters import PublicationFilters
from ge_api.services.run_list_rows import SHAPE

#: The key a stored run carries for each publication it counts toward.
DATASET_KEY = "dataset:"


class _Rows:
    """Minimal result object returned by the mocked session."""

    def all(self) -> list[tuple[object, ...]]:
        """Return no ranked publications, so pagination needs no second query."""
        return []


class _Session:
    """Capture SQLAlchemy statements without connecting to a database."""

    # The mock checks what the statement reads. STA-68 records read-only PostgreSQL
    # parity for exact run counts and ranking under operator and contributor visibility.
    def __init__(self, stored_shape: str = SHAPE) -> None:
        """Initialize the captured statement list and the stored projection's shape."""
        self.statements: list[sa.Executable] = []
        self.stored_shape = stored_shape

    async def execute(
        self, statement: sa.Executable, parameters: object = None
    ) -> _Rows:
        """Record a statement and return an empty fake result."""
        self.statements.append(statement)
        return _Rows()

    async def scalar(self, statement: sa.Executable) -> str:
        """Answer the stored-projection shape this build reads before ranking."""
        return self.stored_shape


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
    """Whether a select projects an expression built on a base table column."""
    return any(
        any(_shares_column(node, column) for node in _walk(projected))
        for projected in statement.selected_columns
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


def _run_counts_cte(statement: object) -> CTE | None:
    """The counts CTE the ranking statement joins its publications to."""
    for node in _walk(statement):
        if isinstance(node, CTE) and node.name == "catalog_run_counts":
            return node
    return None


async def _ranked(
    monkeypatch: pytest.MonkeyPatch, stored_shape: str = SHAPE
) -> tuple[sa.Executable, object]:
    """Rank one keyword search whose only matched publication is the returned id."""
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
    session = _Session(stored_shape)
    await dataset_reads.list_publications(
        session, None, limit=1, offset=0, filters=filters
    )
    assert len(session.statements) == 1
    return session.statements[0], matched_publication_id


@pytest.mark.asyncio
async def test_keyword_counts_read_the_stored_dataset_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A keyword search counts runs from the stored keys naming its own publications."""
    ranked, matched_publication_id = await _ranked(monkeypatch)
    counts = _run_counts_cte(ranked)
    assert counts is not None, (
        "the ranking statement must join a catalog_run_counts CTE"
    )

    keyed = [
        node
        for node in counts.element.selects
        if _projects_column(node, RunListKey.key)
        and _contains_value(node, DATASET_KEY)
        and _contains_value(node, matched_publication_id)
    ]
    assert keyed, (
        "the keyword's matched publication must narrow the stored `dataset:` keys "
        "the counts read, so no member task is probed one at a time"
    )


@pytest.mark.asyncio
async def test_counted_runs_come_from_the_viewer_scoped_stored_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A viewer counts only runs their own access keys open."""
    ranked, _ = await _ranked(monkeypatch)
    counts = _run_counts_cte(ranked)
    assert counts is not None

    scoped = any(
        isinstance(node, CTE) and node.name == "catalog_ranked_jobs"
        for node in _walk(counts.element)
    )
    assert scoped, (
        "the counts must read catalog_ranked_jobs, whose readable gate is the "
        "viewer's run_list_keys rows, so an unopenable run is never counted"
    )


@pytest.mark.asyncio
async def test_unstored_runs_are_counted_through_their_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run the projection has not written yet still counts under its member."""
    ranked, _ = await _ranked(monkeypatch)
    counts = _run_counts_cte(ranked)
    assert counts is not None
    assert isinstance(counts.element, CompoundSelect), (
        "stored rows and runs with no row of this shape are counted in one union"
    )

    members = [
        branch
        for branch in counts.element.selects
        if _contains_column(branch, CanonicalDatasetTask.task_id)
    ]
    assert members, (
        "a run with no stored row must fall back to its pinned member, as the "
        "unfiltered list counts it"
    )


@pytest.mark.asyncio
async def test_a_stale_projection_ranks_from_the_member_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A projection rebuild due leaves the old member join counting, never zero."""
    ranked, _ = await _ranked(monkeypatch, stored_shape="sha256:older")
    counts = _run_counts_cte(ranked)
    assert counts is not None

    probed = [
        node
        for node in _walk(counts.element)
        if isinstance(node, CTE) and node.name == "catalog_matched_members"
    ]
    assert probed, (
        "with the stored rows of another shape, the count must still probe the "
        "matched members, so a rebuild never reports zero scored runs"
    )
    assert not any(
        isinstance(node, CTE) and node.name == "catalog_unstored_runs"
        for node in _walk(counts.element)
    )
