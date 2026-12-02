"""Mock-read regression tests for stored Library publication ranking (STA-208)."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    JobSubmission,
    RunListKey,
    RunListRow,
)
from ge_api.services import dataset_reads
from ge_api.services.dataset_filters import PublicationFilters
from ge_core.ports.identity import Principal, Role


class _Rows:
    """Minimal result wrapper for mocked session execute calls."""

    def __init__(self, rows: list[object]) -> None:
        """Store rows to return from .all() or .tuples()."""
        self._rows = rows

    def all(self) -> list[object]:
        """Return all stored rows."""
        return list(self._rows)

    def tuples(self) -> _Rows:
        """Return self for tuple unpacking."""
        return self


def _compile(stmt: object) -> str:
    """Compile a SQLAlchemy statement with PostgreSQL dialect."""
    return str(
        stmt.compile(  # type: ignore[attr-defined]
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )


def _publication(
    dataset_id: UUID,
    name: str,
    *,
    signed_in: int,
    public: int,
) -> SimpleNamespace:
    """Build a minimal publication row with both stored count columns."""
    return SimpleNamespace(
        dataset_id=dataset_id,
        name=name,
        version="1.0.0",
        source_published_at=datetime(2026, 11, 1, tzinfo=UTC),
        created_at=datetime(2026, 11, 1, tzinfo=UTC),
        signed_in_scored_run_count=signed_in,
        public_scored_run_count=public,
    )


def _dataset(dataset_id: UUID) -> SimpleNamespace:
    """Build a minimal legacy dataset row."""
    return SimpleNamespace(
        dataset_id=dataset_id,
        org="bench",
        task_count=4,
        description="Benchmark",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("principal", "expected_column"),
    [
        (None, "public_scored_run_count"),
        (
            Principal(user_id="member-a", role=Role.CONTRIBUTOR),
            "signed_in_scored_run_count",
        ),
        (
            Principal(user_id="member-b", role=Role.CONTRIBUTOR),
            "signed_in_scored_run_count",
        ),
        (Principal(user_id="admin-1", role=Role.ADMIN), "signed_in_scored_run_count"),
    ],
    ids=["anonymous", "member-a", "member-b", "admin"],
)
async def test_home_ranking_reads_stored_publication_count_without_job_scans(
    principal: Principal | None, expected_column: str
) -> None:
    """Unfiltered home ranking reads stored counts directly and skips job tables."""
    first, second = uuid4(), uuid4()
    session = Mock()
    session.execute = AsyncMock(
        side_effect=[
            _Rows([(first, 12), (second, 3)]),
            _Rows(
                [
                    (
                        _publication(first, "alpha", signed_in=12, public=12),
                        _dataset(first),
                    ),
                    (
                        _publication(second, "beta", signed_in=3, public=3),
                        _dataset(second),
                    ),
                ]
            ),
        ]
    )

    listing = await dataset_reads.list_publications(
        session, principal, limit=10, offset=0
    )

    rank_sql = _compile(session.execute.await_args_list[0].args[0])
    assert f"canonical_dataset_publications.{expected_column}" in rank_sql
    assert f"canonical_dataset_publications.{expected_column} DESC" in rank_sql
    assert (
        "canonical_dataset_publications.source_published_at DESC NULLS LAST" in rank_sql
    )
    assert "canonical_dataset_publications.name ASC" in rank_sql
    assert JobSubmission.__tablename__ not in rank_sql
    assert RunListRow.__tablename__ not in rank_sql
    assert RunListKey.__tablename__ not in rank_sql
    assert [
        (row.publication.dataset_id, row.scored_run_count) for row in listing.rows
    ] == [(first, 12), (second, 3)]


@pytest.mark.asyncio
async def test_taxonomy_filter_keeps_stored_ranking_and_viewer_member_filter() -> None:
    """Taxonomy filters narrow visible publications while keeping stored ranking."""
    viewer = Principal(user_id="member-a", role=Role.CONTRIBUTOR)
    matched = uuid4()
    session = Mock()
    session.execute = AsyncMock(
        side_effect=[
            _Rows([(matched, 5)]),
            _Rows(
                [
                    (
                        _publication(matched, "fin", signed_in=5, public=2),
                        _dataset(matched),
                    )
                ]
            ),
            _Rows([(matched, 2)]),
        ]
    )

    listing = await dataset_reads.list_publications(
        session,
        viewer,
        limit=10,
        offset=0,
        filters=PublicationFilters(domains=("finance_accounting",)),
    )

    rank_sql = _compile(session.execute.await_args_list[0].args[0])
    assert CanonicalDatasetPublication.__tablename__ in rank_sql
    assert "signed_in_scored_run_count DESC" in rank_sql
    assert JobSubmission.__tablename__ not in rank_sql
    assert RunListRow.__tablename__ not in rank_sql
    assert "tasks.contributor_id = 'member-a'" in rank_sql
    assert listing.rows[0].scored_run_count == 5
    assert listing.rows[0].matching_task_count == 2
