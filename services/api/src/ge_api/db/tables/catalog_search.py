"""Stored versions of the catalog search index and the Library search word sets."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp


class CatalogSearchIndexVersion(Base):
    """One built index in the CAS; each API process serves the newest row."""

    __tablename__ = "catalog_search_indexes"

    digest: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    task_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    built_at: Mapped[datetime] = mapped_column(
        Timestamp, nullable=False, server_default=sa.func.now()
    )


class BenchmarkSearchDocument(Base):
    """One current benchmark's stored word set; its digest says when it changed."""

    __tablename__ = "benchmark_search_documents"

    dataset_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE"),
        primary_key=True,
    )
    digest: Mapped[str] = mapped_column(sa.Text, nullable=False)


class BenchmarkSearchChunk(Base):
    """Whole lowercase tokens of one word set, in order; Zero matches a word in one."""

    __tablename__ = "benchmark_search_chunks"

    dataset_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("benchmark_search_documents.dataset_id", ondelete="CASCADE"),
        primary_key=True,
    )
    chunk: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    words: Mapped[str] = mapped_column(sa.Text, nullable=False)
