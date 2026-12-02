"""Regression tests for keyword-filtered Library ranking on stored counts."""

from __future__ import annotations

from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import CanonicalDatasetPublication, JobSubmission, RunListRow
from ge_api.services import dataset_reads
from ge_api.services.dataset_filters import PublicationFilters


class _Rows:
    """Minimal result object returned by the mocked session."""

    def all(self) -> list[tuple[object, ...]]:
        """Return no ranked publications, so pagination needs no second query."""
        return []


class _Session:
    """Capture SQLAlchemy statements without connecting to a database."""

    def __init__(self) -> None:
        """Initialize the captured statement list."""
        self.statements: list[sa.Executable] = []

    async def execute(self, statement: sa.Executable) -> _Rows:
        """Record a statement and return an empty fake result."""
        self.statements.append(statement)
        return _Rows()


@pytest.mark.asyncio
async def test_keyword_publication_scope_filters_publications_and_reads_stored_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keyword filters constrain matched publications and rank by stored counts."""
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
    sql = str(
        session.statements[0].compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )
    assert CanonicalDatasetPublication.__tablename__ in sql
    assert str(matched_publication_id) in sql
    assert "public_scored_run_count DESC" in sql
    assert JobSubmission.__tablename__ not in sql
    assert RunListRow.__tablename__ not in sql
