"""Fast unit tests for benchmark facet scopes and stored counts (STA-261, STA-226)."""

from __future__ import annotations

import importlib.util
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import (
    BenchmarkFacetCount,
    BenchmarkFacetCountStale,
    BenchmarkFacetPair,
    BenchmarkFacetSummary,
    BenchmarkFacetSummaryStale,
    BenchmarkFacetViewerOnlyCount,
    BenchmarkFacetViewerOnlyStale,
    SiteCounts,
    Task,
)
from ge_api.services.dataset_facets import (
    _members,
    _text_members,
    facet_counts,
    facet_summaries,
    rebuild_benchmark_facets,
    viewer_only_facet_counts,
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
        stamps: tuple[str | None, str | None, str | None, bool] | None,
        marked_pairs: list[UUID] | None = None,
        marked_counts: list[UUID] | None = None,
        marked_summaries: list[UUID] | None = None,
        marked_viewer_only: list[UUID] | None = None,
        newer_registered: bool = False,
    ) -> None:
        """Configure returned taxonomy stamps, viewer-only flag, marks, and overlap."""
        self._stamps = stamps
        self._marked_pairs = list(marked_pairs or [])
        self._marked_counts = list(marked_counts or [])
        self._marked_summaries = list(marked_summaries or [])
        self._marked_viewer_only = list(marked_viewer_only or [])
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
        """Record *statement* and return stale publication ids for its table."""
        self.executed.append(statement)
        sql = str(statement)
        if BenchmarkFacetCountStale.__tablename__ in sql:
            return _FakeResult(self._marked_counts)
        if BenchmarkFacetSummaryStale.__tablename__ in sql:
            return _FakeResult(self._marked_summaries)
        if BenchmarkFacetViewerOnlyStale.__tablename__ in sql:
            return _FakeResult(self._marked_viewer_only)
        return _FakeResult(self._marked_pairs)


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
    assert "LEFT OUTER JOIN task_taxonomy_assignments" in sql
    assert "LEFT OUTER JOIN task_taxonomy_registry_terms" in sql
    assert "members.dataset_id AS dataset_id, members.ordinal AS ordinal" in sql

    branches = sql.split(" UNION ALL ")
    assert len(branches) == 3

    domain_branch, capability_branch, pair_branch = branches
    assert "CAST(NULL AS TEXT) AS capability_key" in domain_branch
    assert "count(DISTINCT member_facet_keys.ordinal) AS task_count" in domain_branch
    assert "member_facet_keys.domain_key IS NOT NULL" in domain_branch
    assert (
        "GROUP BY member_facet_keys.dataset_id, member_facet_keys.domain_key"
        in domain_branch
    )

    assert "CAST(NULL AS TEXT) AS domain_key" in capability_branch
    assert (
        "count(DISTINCT member_facet_keys.ordinal) AS task_count" in capability_branch
    )
    assert "member_facet_keys.capability_key IS NOT NULL" in capability_branch
    assert (
        "GROUP BY member_facet_keys.dataset_id, member_facet_keys.capability_key"
        in capability_branch
    )

    assert "count(DISTINCT member_facet_keys.ordinal) AS task_count" in pair_branch
    assert "member_facet_keys.domain_key IS NOT NULL" in pair_branch
    assert "member_facet_keys.capability_key IS NOT NULL" in pair_branch
    assert (
        "GROUP BY member_facet_keys.dataset_id, member_facet_keys.domain_key, "
        "member_facet_keys.capability_key" in pair_branch
    )


@pytest.mark.asyncio
async def test_rebuild_benchmark_facets_rebuilds_when_count_stamp_missing() -> None:
    """Missing `facet_counts_taxonomy_version` triggers a full rebuild of all four."""
    session = _FakeRebuildSession(
        stamps=(TAXONOMY_REGISTRY.version, None, None, False),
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
        stmt.startswith(f"DELETE FROM {BenchmarkFacetSummary.__tablename__}")
        for stmt in sqls
    )
    assert any(
        f"INSERT INTO {BenchmarkFacetSummary.__tablename__}" in stmt for stmt in sqls
    )
    assert any(
        stmt.startswith(f"DELETE FROM {BenchmarkFacetViewerOnlyCount.__tablename__}")
        for stmt in sqls
    )
    assert any(
        f"INSERT INTO {BenchmarkFacetViewerOnlyCount.__tablename__}" in stmt
        for stmt in sqls
    )
    assert any(
        f"UPDATE {SiteCounts.__tablename__}" in stmt
        and "facets_taxonomy_version" in stmt
        and "facet_counts_taxonomy_version" in stmt
        and "facet_summaries_taxonomy_version" in stmt
        and "viewer_only_facet_counts_ready" in stmt
        for stmt in sqls
    )


@pytest.mark.asyncio
async def test_rebuild_benchmark_facets_updates_only_marked_when_stamps_match() -> None:
    """When all stamps match, only marked publications are rebuilt in all tables."""
    marked_id = uuid4()
    session = _FakeRebuildSession(
        stamps=(
            TAXONOMY_REGISTRY.version,
            TAXONOMY_REGISTRY.version,
            TAXONOMY_REGISTRY.version,
            True,
        ),
        marked_pairs=[marked_id],
        marked_counts=[marked_id],
        marked_summaries=[marked_id],
        marked_viewer_only=[marked_id],
    )
    await rebuild_benchmark_facets(session)  # type: ignore[arg-type]

    sqls = [str(stmt) for stmt in session.executed]
    assert any(
        stmt.startswith(f"DELETE FROM {BenchmarkFacetPair.__tablename__} WHERE")
        for stmt in sqls
    )
    assert any(
        stmt.startswith(f"DELETE FROM {BenchmarkFacetCount.__tablename__} WHERE")
        for stmt in sqls
    )
    assert any(
        f"INSERT INTO {BenchmarkFacetCount.__tablename__}" in stmt for stmt in sqls
    )
    assert any(
        stmt.startswith(f"DELETE FROM {BenchmarkFacetSummary.__tablename__} WHERE")
        for stmt in sqls
    )
    assert any(
        f"INSERT INTO {BenchmarkFacetSummary.__tablename__}" in stmt for stmt in sqls
    )
    assert any(
        stmt.startswith(
            f"DELETE FROM {BenchmarkFacetViewerOnlyCount.__tablename__} WHERE"
        )
        for stmt in sqls
    )
    assert any(
        f"INSERT INTO {BenchmarkFacetViewerOnlyCount.__tablename__}" in stmt
        for stmt in sqls
    )
    assert not any(f"UPDATE {SiteCounts.__tablename__}" in stmt for stmt in sqls)


@pytest.mark.asyncio
async def test_rebuild_benchmark_facets_rebuilds_counts_after_pair_drain() -> None:
    """Count-only stale marks still rebuild counts after an older API drains pairs."""
    marked_id = uuid4()
    session = _FakeRebuildSession(
        stamps=(
            TAXONOMY_REGISTRY.version,
            TAXONOMY_REGISTRY.version,
            TAXONOMY_REGISTRY.version,
            True,
        ),
        marked_pairs=[],
        marked_counts=[marked_id],
    )
    await rebuild_benchmark_facets(session)  # type: ignore[arg-type]

    sqls = [str(stmt) for stmt in session.executed]
    assert any(
        stmt.startswith(f"DELETE FROM {BenchmarkFacetCountStale.__tablename__} WHERE")
        for stmt in sqls
    )
    assert any(
        stmt.startswith(f"DELETE FROM {BenchmarkFacetCount.__tablename__} WHERE")
        for stmt in sqls
    )
    assert any(
        f"INSERT INTO {BenchmarkFacetCount.__tablename__}" in stmt for stmt in sqls
    )
    assert not any(
        f"INSERT INTO {BenchmarkFacetPair.__tablename__}" in stmt for stmt in sqls
    )
    assert not any(
        f"INSERT INTO {BenchmarkFacetSummary.__tablename__}" in stmt for stmt in sqls
    )
    assert not any(f"UPDATE {SiteCounts.__tablename__}" in stmt for stmt in sqls)


@pytest.mark.asyncio
async def test_rebuild_benchmark_facets_rebuilds_counts_for_pair_only_mark() -> None:
    """A pair-only mark from an in-flight pre-migration write still rebuilds all."""
    marked_id = uuid4()
    session = _FakeRebuildSession(
        stamps=(
            TAXONOMY_REGISTRY.version,
            TAXONOMY_REGISTRY.version,
            TAXONOMY_REGISTRY.version,
            True,
        ),
        marked_pairs=[marked_id],
        marked_counts=[],
    )
    await rebuild_benchmark_facets(session)  # type: ignore[arg-type]

    sqls = [str(stmt) for stmt in session.executed]
    assert any(
        stmt.startswith(f"DELETE FROM {BenchmarkFacetPair.__tablename__} WHERE")
        for stmt in sqls
    )
    assert any(
        stmt.startswith(f"DELETE FROM {BenchmarkFacetCount.__tablename__} WHERE")
        for stmt in sqls
    )
    assert any(
        f"INSERT INTO {BenchmarkFacetCount.__tablename__}" in stmt for stmt in sqls
    )
    assert any(
        stmt.startswith(f"DELETE FROM {BenchmarkFacetSummary.__tablename__} WHERE")
        for stmt in sqls
    )
    assert any(
        f"INSERT INTO {BenchmarkFacetSummary.__tablename__}" in stmt for stmt in sqls
    )
    assert any(
        stmt.startswith(
            f"DELETE FROM {BenchmarkFacetViewerOnlyCount.__tablename__} WHERE"
        )
        for stmt in sqls
    )
    assert not any(f"UPDATE {SiteCounts.__tablename__}" in stmt for stmt in sqls)


def test_viewer_only_facet_counts_sql_filters_current_non_benchmark_members() -> None:
    """`viewer_only_facet_counts` groups current non-benchmark rows by key/dataset."""
    sql = _compile_pg(viewer_only_facet_counts())
    assert "JOIN canonical_dataset_tasks" in sql
    assert "JOIN canonical_dataset_publications" in sql
    assert "canonical_dataset_publications.is_current IS true" in sql
    assert "JOIN task_keys" in sql
    assert "tasks.visibility IN" in sql
    assert "'benchmark'" not in sql
    assert "GROUP BY task_keys.key, canonical_dataset_tasks.dataset_id" in sql

    scoped_sql = _compile_pg(viewer_only_facet_counts([uuid4()]))
    assert "canonical_dataset_tasks.dataset_id = ANY" in scoped_sql


@pytest.mark.asyncio
async def test_rebuild_benchmark_facets_initializes_viewer_only_only() -> None:
    """When only `viewer_only_facet_counts_ready` is False, other tables stay put."""
    session = _FakeRebuildSession(
        stamps=(
            TAXONOMY_REGISTRY.version,
            TAXONOMY_REGISTRY.version,
            TAXONOMY_REGISTRY.version,
            False,
        ),
    )
    await rebuild_benchmark_facets(session)  # type: ignore[arg-type]

    sqls = [str(stmt) for stmt in session.executed]
    assert not any(
        stmt.startswith(f"DELETE FROM {BenchmarkFacetPair.__tablename__}")
        for stmt in sqls
    )
    assert not any(
        stmt.startswith(f"DELETE FROM {BenchmarkFacetCount.__tablename__}")
        for stmt in sqls
    )
    assert not any(
        stmt.startswith(f"DELETE FROM {BenchmarkFacetSummary.__tablename__}")
        for stmt in sqls
    )
    assert any(
        stmt.startswith(f"DELETE FROM {BenchmarkFacetViewerOnlyCount.__tablename__}")
        for stmt in sqls
    )
    assert any(
        f"INSERT INTO {BenchmarkFacetViewerOnlyCount.__tablename__}" in stmt
        for stmt in sqls
    )
    assert any(
        f"UPDATE {SiteCounts.__tablename__}" in stmt
        and "viewer_only_facet_counts_ready" in stmt
        for stmt in sqls
    )


@pytest.mark.asyncio
async def test_rebuild_benchmark_facets_rebuilds_viewer_only_for_viewer_only_mark() -> (
    None
):
    """A viewer-only mark (e.g. from `task_keys`) updates only viewer-only counts."""
    marked_id = uuid4()
    session = _FakeRebuildSession(
        stamps=(
            TAXONOMY_REGISTRY.version,
            TAXONOMY_REGISTRY.version,
            TAXONOMY_REGISTRY.version,
            True,
        ),
        marked_viewer_only=[marked_id],
    )
    await rebuild_benchmark_facets(session)  # type: ignore[arg-type]

    sqls = [str(stmt) for stmt in session.executed]
    assert any(
        stmt.startswith(
            f"DELETE FROM {BenchmarkFacetViewerOnlyStale.__tablename__} WHERE"
        )
        for stmt in sqls
    )
    assert any(
        stmt.startswith(
            f"DELETE FROM {BenchmarkFacetViewerOnlyCount.__tablename__} WHERE"
        )
        for stmt in sqls
    )
    assert any(
        f"INSERT INTO {BenchmarkFacetViewerOnlyCount.__tablename__}" in stmt
        for stmt in sqls
    )
    assert not any(
        f"INSERT INTO {BenchmarkFacetPair.__tablename__}" in stmt for stmt in sqls
    )
    assert not any(
        f"INSERT INTO {BenchmarkFacetCount.__tablename__}" in stmt for stmt in sqls
    )
    assert not any(
        f"INSERT INTO {BenchmarkFacetSummary.__tablename__}" in stmt for stmt in sqls
    )
    assert not any(f"UPDATE {SiteCounts.__tablename__}" in stmt for stmt in sqls)


def test_migration_mark_benchmark_facets_stale_writes_both_stale_tables() -> None:
    """The counts migration updates `mark_benchmark_facets_stale` for both tables."""
    migration_path = (
        Path(__file__).resolve().parents[1]
        / "migrations/versions/20261203_benchmark_facet_counts.py"
    )
    spec = importlib.util.spec_from_file_location("facet_counts_mig", migration_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    mark_both: str = module._MARK_BOTH
    assert "INSERT INTO benchmark_facet_stale (dataset_id)" in mark_both
    assert "INSERT INTO benchmark_facet_count_stale (dataset_id)" in mark_both
    assert mark_both.count("FOR KEY SHARE SKIP LOCKED") == 2
    assert "PERFORM pg_notify('site_counts', '');" in mark_both

    mark_pairs_only: str = module._MARK_PAIRS_ONLY
    assert "INSERT INTO benchmark_facet_stale (dataset_id)" in mark_pairs_only
    assert "benchmark_facet_count_stale" not in mark_pairs_only


@pytest.mark.asyncio
async def test_rebuild_benchmark_facets_skips_when_both_stamps_match_and_no_marks() -> (
    None
):
    """Steady state with no stale marks performs no deletes or inserts."""
    session = _FakeRebuildSession(
        stamps=(
            TAXONOMY_REGISTRY.version,
            TAXONOMY_REGISTRY.version,
            TAXONOMY_REGISTRY.version,
            True,
        ),
    )
    await rebuild_benchmark_facets(session)  # type: ignore[arg-type]

    sqls = [str(stmt) for stmt in session.executed]
    assert not any(
        stmt.startswith(f"DELETE FROM {BenchmarkFacetCount.__tablename__}")
        for stmt in sqls
    )
    assert not any(
        stmt.startswith(f"DELETE FROM {BenchmarkFacetPair.__tablename__}")
        for stmt in sqls
    )
    assert not any(
        stmt.startswith(f"DELETE FROM {BenchmarkFacetSummary.__tablename__}")
        for stmt in sqls
    )
    assert not any(
        stmt.startswith(f"DELETE FROM {BenchmarkFacetViewerOnlyCount.__tablename__}")
        for stmt in sqls
    )
    assert not any(
        f"INSERT INTO {BenchmarkFacetCount.__tablename__}" in stmt for stmt in sqls
    )
    assert not any(
        f"INSERT INTO {BenchmarkFacetPair.__tablename__}" in stmt for stmt in sqls
    )
    assert not any(
        f"INSERT INTO {BenchmarkFacetSummary.__tablename__}" in stmt for stmt in sqls
    )
    assert not any(
        f"INSERT INTO {BenchmarkFacetViewerOnlyCount.__tablename__}" in stmt
        for stmt in sqls
    )


@pytest.mark.asyncio
async def test_rebuild_benchmark_facets_bails_when_newer_taxonomy_stamped() -> None:
    """An older process never overwrites pairs, counts, or summaries from newer tax."""
    session = _FakeRebuildSession(
        stamps=("v99", "v99", "v99", True),
        marked_pairs=[uuid4()],
        marked_counts=[uuid4()],
        marked_summaries=[uuid4()],
        marked_viewer_only=[uuid4()],
        newer_registered=True,
    )
    await rebuild_benchmark_facets(session)  # type: ignore[arg-type]

    sqls = [str(stmt) for stmt in session.executed]
    assert not any(BenchmarkFacetCount.__tablename__ in stmt for stmt in sqls)
    assert not any(BenchmarkFacetPair.__tablename__ in stmt for stmt in sqls)
    assert not any(BenchmarkFacetSummary.__tablename__ in stmt for stmt in sqls)
    assert not any(BenchmarkFacetViewerOnlyCount.__tablename__ in stmt for stmt in sqls)
    assert not any(f"UPDATE {SiteCounts.__tablename__}" in stmt for stmt in sqls)


@pytest.mark.asyncio
async def test_rebuild_benchmark_facets_bails_when_only_count_stamp_is_newer() -> None:
    """A newer count stamp stops an older process even if the pair stamp matches."""
    session = _FakeRebuildSession(
        stamps=(TAXONOMY_REGISTRY.version, "v99", TAXONOMY_REGISTRY.version, True),
        marked_pairs=[uuid4()],
        marked_counts=[uuid4()],
        marked_summaries=[uuid4()],
        marked_viewer_only=[uuid4()],
        newer_registered=True,
    )
    await rebuild_benchmark_facets(session)  # type: ignore[arg-type]

    sqls = [str(stmt) for stmt in session.executed]
    assert not any(BenchmarkFacetCount.__tablename__ in stmt for stmt in sqls)
    assert not any(BenchmarkFacetPair.__tablename__ in stmt for stmt in sqls)
    assert not any(BenchmarkFacetSummary.__tablename__ in stmt for stmt in sqls)
    assert not any(BenchmarkFacetViewerOnlyCount.__tablename__ in stmt for stmt in sqls)
    assert not any(f"UPDATE {SiteCounts.__tablename__}" in stmt for stmt in sqls)


def test_facet_summaries_sql_aggregates_pairs_per_dataset_deterministically() -> None:
    """`facet_summaries` packs one ordered JSONB array per publication from pairs."""
    sql = _compile_pg(facet_summaries())
    assert "jsonb_agg(" in sql
    assert "jsonb_build_array(" in sql
    assert "NULLS LAST" in sql
    assert "GROUP BY benchmark_facet_pairs.dataset_id" in sql

    scoped_sql = _compile_pg(facet_summaries([uuid4()]))
    assert "benchmark_facet_pairs.dataset_id = ANY" in scoped_sql


@pytest.mark.asyncio
async def test_rebuild_benchmark_facets_initializes_summaries_only() -> None:
    """Missing `facet_summaries_taxonomy_version` builds summaries from stored pairs."""
    session = _FakeRebuildSession(
        stamps=(TAXONOMY_REGISTRY.version, TAXONOMY_REGISTRY.version, None, True),
    )
    await rebuild_benchmark_facets(session)  # type: ignore[arg-type]

    sqls = [str(stmt) for stmt in session.executed]
    assert not any(
        stmt.startswith(f"DELETE FROM {BenchmarkFacetPair.__tablename__}")
        for stmt in sqls
    )
    assert not any(
        stmt.startswith(f"DELETE FROM {BenchmarkFacetCount.__tablename__}")
        for stmt in sqls
    )
    assert any(
        stmt.startswith(f"DELETE FROM {BenchmarkFacetSummary.__tablename__}")
        for stmt in sqls
    )
    assert any(
        f"INSERT INTO {BenchmarkFacetSummary.__tablename__}" in stmt for stmt in sqls
    )
    assert any(
        f"UPDATE {SiteCounts.__tablename__}" in stmt
        and "facet_summaries_taxonomy_version" in stmt
        for stmt in sqls
    )


@pytest.mark.asyncio
async def test_rebuild_benchmark_facets_rebuilds_summaries_after_pair_drain() -> None:
    """Summary-only stale marks rebuild summaries after an older API drains pairs."""
    marked_id = uuid4()
    session = _FakeRebuildSession(
        stamps=(
            TAXONOMY_REGISTRY.version,
            TAXONOMY_REGISTRY.version,
            TAXONOMY_REGISTRY.version,
            True,
        ),
        marked_summaries=[marked_id],
    )
    await rebuild_benchmark_facets(session)  # type: ignore[arg-type]

    sqls = [str(stmt) for stmt in session.executed]
    assert any(
        stmt.startswith(f"DELETE FROM {BenchmarkFacetSummaryStale.__tablename__} WHERE")
        for stmt in sqls
    )
    assert any(
        stmt.startswith(f"DELETE FROM {BenchmarkFacetSummary.__tablename__} WHERE")
        for stmt in sqls
    )
    assert any(
        f"INSERT INTO {BenchmarkFacetSummary.__tablename__}" in stmt for stmt in sqls
    )
    assert not any(
        f"INSERT INTO {BenchmarkFacetPair.__tablename__}" in stmt for stmt in sqls
    )
    assert not any(
        f"INSERT INTO {BenchmarkFacetCount.__tablename__}" in stmt for stmt in sqls
    )
    assert not any(f"UPDATE {SiteCounts.__tablename__}" in stmt for stmt in sqls)


@pytest.mark.asyncio
async def test_rebuild_benchmark_facets_bails_when_only_summary_stamp_is_newer() -> (
    None
):
    """A newer summary stamp stops an older process from overwriting summaries."""
    session = _FakeRebuildSession(
        stamps=(TAXONOMY_REGISTRY.version, TAXONOMY_REGISTRY.version, "v99", True),
        marked_summaries=[uuid4()],
        newer_registered=True,
    )
    await rebuild_benchmark_facets(session)  # type: ignore[arg-type]

    sqls = [str(stmt) for stmt in session.executed]
    assert not any(BenchmarkFacetSummary.__tablename__ in stmt for stmt in sqls)
    assert not any(f"UPDATE {SiteCounts.__tablename__}" in stmt for stmt in sqls)


def test_summaries_migration_marks_all_four_stale_tables_and_downgrades() -> None:
    """The summaries migration wires summary stale marks cleanly in upgrade and down."""
    migration_path = (
        Path(__file__).resolve().parents[1]
        / "migrations/versions/20261208_benchmark_facet_summaries.py"
    )
    spec = importlib.util.spec_from_file_location("facet_summaries_mig", migration_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    mark_all: str = module._MARK_ALL_WITH_SUMMARY
    assert "INSERT INTO benchmark_facet_stale (dataset_id)" in mark_all
    assert "INSERT INTO benchmark_facet_count_stale (dataset_id)" in mark_all
    assert "INSERT INTO benchmark_facet_summary_stale (dataset_id)" in mark_all
    assert "INSERT INTO benchmark_facet_viewer_only_stale (dataset_id)" in mark_all
    assert mark_all.count("FOR KEY SHARE SKIP LOCKED") == 4
    assert "PERFORM pg_notify('site_counts', '');" in mark_all

    mark_prev: str = module._MARK_WITHOUT_SUMMARY
    assert "benchmark_facet_summary_stale" not in mark_prev
    assert mark_prev.count("FOR KEY SHARE SKIP LOCKED") == 3

    assert "benchmark_facet_summaries" in module._MEMBER_STALE_WITH_SUMMARY
    assert "benchmark_facet_summaries" not in module._MEMBER_STALE_WITHOUT_SUMMARY
