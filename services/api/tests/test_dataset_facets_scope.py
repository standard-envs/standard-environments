"""Fast unit tests for benchmark facet scopes and stored counts (STA-261, STA-226)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import BenchmarkFacetCount, BenchmarkFacetPair, SiteCounts, Task
from ge_api.services.dataset_facets import (
    _members,
    _text_members,
    facet_counts,
    rebuild_benchmark_facets,
)
from ge_api.services.dataset_filters import PublicationFilters
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.task_taxonomy import TAXONOMY_REGISTRY


def _compile_pg(statement: Any) -> str:
    """Render a SQLAlchemy statement with PostgreSQL dialect SQL for assertion."""
    return str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


@dataclass
class _FakeResult:
    """Minimal AsyncSession result stub for unit-testing `rebuild_benchmark_facets`."""

    rows: list[Any] = field(default_factory=list)

    def first(self) -> Any:
        """Return the first row or None."""
        return self.rows[0] if self.rows else None

    def scalar(self) -> Any:
        """Return the single scalar value or None."""
        if not self.rows:
            return None
        row = self.rows[0]
        return row[0] if isinstance(row, tuple) else row

    def all(self) -> list[Any]:
        """Return all rows."""
        return list(self.rows)


class _FakeRebuildSession:
    """Mock AsyncSession recording SQL issued by `rebuild_benchmark_facets`."""

    def __init__(
        self,
        *,
        stamps: tuple[str | None, str | None] | None,
        marked: list[UUID],
        newer_registered: bool = False,
    ) -> None:
        """Configure returned taxonomy stamps, stale marks, and overlap flag."""
        self._stamps = stamps
        self._marked = marked
        self._newer_registered = newer_registered
        self.executed: list[Any] = []

    async def execute(self, statement: Any) -> _FakeResult:
        """Record *statement* and return the configured stamp tuple when queried."""
        self.executed.append(statement)
        sql = str(statement)
        if "facets_taxonomy_version" in sql and sql.lstrip().startswith("SELECT"):
            return _FakeResult([] if self._stamps is None else [self._stamps])
        return _FakeResult([])

    async def scalar(self, statement: Any) -> Any:
        """Record *statement* and return whether a newer taxonomy was detected."""
        self.executed.append(statement)
        return self._newer_registered

    async def scalars(self, statement: Any) -> _FakeResult:
        """Record *statement* and return the configured stale publication ids."""
        self.executed.append(statement)
        return _FakeResult(self._marked)


def test_text_members_narrows_only_to_a_resolved_text_match() -> None:
    """No resolved ids reads every member, so a stamp-moved read still counts every
    benchmark; a resolved match drives its own ids, empty or not.
    Review: routing into `facet_pairs` was not asserted: it is visible only as the
    statement's shape, and the shared-catalog parity check is that record."""
    viewer = Principal(user_id="member-1", role=Role.CONTRIBUTOR)
    assert _text_members(viewer, PublicationFilters(q="health")) is None
    assert (
        _text_members(viewer, PublicationFilters(q="health", search_tasks=True)) is None
    )
    found = PublicationFilters(q="health", search_tasks=True, text_task_ids=[uuid4()])
    assert _text_members(viewer, found) is not None
    empty = PublicationFilters(q="health", search_tasks=True, text_task_ids=[])
    assert _text_members(viewer, empty) is not None


def test_facet_counts_unions_all_three_single_select_distinct_ordinals() -> None:
    """`facet_counts` counts distinct ordinals across all three single-select shapes."""
    members = _members(Task.visibility == TaskVisibility.BENCHMARK)
    sql = _compile_pg(facet_counts(members))
    assert sql.count("UNION ALL") == 2
    assert sql.count("count(DISTINCT member_facet_keys.ordinal)") == 3
    assert "member_facet_keys.domain_key IS NOT NULL" in sql
    assert "member_facet_keys.capability_key IS NOT NULL" in sql
    assert "CAST(NULL AS TEXT) AS capability_key" in sql
    assert "CAST(NULL AS TEXT) AS domain_key" in sql


@pytest.mark.asyncio
async def test_rebuild_benchmark_facets_rebuilds_when_count_stamp_missing() -> None:
    """Missing `facet_counts_taxonomy_version` triggers a full rebuild of both."""
    session = _FakeRebuildSession(
        stamps=(TAXONOMY_REGISTRY.version, None),
        marked=[],
    )
    await rebuild_benchmark_facets(session)  # type: ignore[arg-type]

    sqls = [str(stmt) for stmt in session.executed]
    assert any(
        stmt.startswith(f"DELETE FROM {BenchmarkFacetPair.__tablename__}")
        for stmt in sqls
    )
    assert any(
        stmt.startswith(f"DELETE FROM {BenchmarkFacetCount.__tablename__}")
        for stmt in sqls
    )
    assert any(
        f"INSERT INTO {BenchmarkFacetCount.__tablename__}" in stmt for stmt in sqls
    )
    assert any(
        f"UPDATE {SiteCounts.__tablename__}" in stmt
        and "facets_taxonomy_version" in stmt
        and "facet_counts_taxonomy_version" in stmt
        for stmt in sqls
    )


@pytest.mark.asyncio
async def test_rebuild_benchmark_facets_updates_only_marked_when_stamps_match() -> None:
    """When both stamps match, only marked publications are rebuilt in both tables."""
    marked_id = uuid4()
    session = _FakeRebuildSession(
        stamps=(TAXONOMY_REGISTRY.version, TAXONOMY_REGISTRY.version),
        marked=[marked_id],
    )
    await rebuild_benchmark_facets(session)  # type: ignore[arg-type]

    sqls = [str(stmt) for stmt in session.executed]
    assert any(
        stmt.startswith(f"DELETE FROM {BenchmarkFacetCount.__tablename__} WHERE")
        for stmt in sqls
    )
    assert any(
        f"INSERT INTO {BenchmarkFacetCount.__tablename__}" in stmt for stmt in sqls
    )
    assert not any(f"UPDATE {SiteCounts.__tablename__}" in stmt for stmt in sqls)


@pytest.mark.asyncio
async def test_rebuild_benchmark_facets_skips_when_both_stamps_match_and_no_marks() -> (
    None
):
    """Steady state with no stale marks performs no deletes or inserts."""
    session = _FakeRebuildSession(
        stamps=(TAXONOMY_REGISTRY.version, TAXONOMY_REGISTRY.version),
        marked=[],
    )
    await rebuild_benchmark_facets(session)  # type: ignore[arg-type]

    sqls = [str(stmt) for stmt in session.executed]
    assert not any(
        f"INSERT INTO {BenchmarkFacetCount.__tablename__}" in stmt for stmt in sqls
    )
    assert not any(
        f"INSERT INTO {BenchmarkFacetPair.__tablename__}" in stmt for stmt in sqls
    )


@pytest.mark.asyncio
async def test_rebuild_benchmark_facets_bails_when_newer_taxonomy_stamped() -> None:
    """An older process never overwrites pairs or counts from a newer taxonomy."""
    session = _FakeRebuildSession(
        stamps=("v99", "v99"),
        marked=[uuid4()],
        newer_registered=True,
    )
    await rebuild_benchmark_facets(session)  # type: ignore[arg-type]

    sqls = [str(stmt) for stmt in session.executed]
    assert not any(BenchmarkFacetCount.__tablename__ in stmt for stmt in sqls)
    assert not any(BenchmarkFacetPair.__tablename__ in stmt for stmt in sqls)
    assert not any(f"UPDATE {SiteCounts.__tablename__}" in stmt for stmt in sqls)
