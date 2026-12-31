"""Stored versions of the catalog search index and the Library search word sets."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp, digest_check
from ge_api.db.tables.stored_rounds import Xid8


class CatalogSearchIndexVersion(Base):
    """One built index in the CAS; each API process serves the newest row."""

    __tablename__ = "catalog_search_indexes"

    digest: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    task_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    built_at: Mapped[datetime] = mapped_column(
        Timestamp, nullable=False, server_default=sa.func.now()
    )
    #: What `index_builder` returned for this build; NULL on rows older than the column.
    builder: Mapped[str | None] = mapped_column(sa.Text)


class CatalogSearchChange(Base):
    """One committed transaction whose catalog change no stored version holds yet."""

    __tablename__ = "catalog_search_changes"

    txid: Mapped[int] = mapped_column(
        Xid8(),
        primary_key=True,
        server_default=sa.text("pg_current_xact_id()"),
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
    """Packed tokens or a long-token window from one lowercase word set."""

    __tablename__ = "benchmark_search_chunks"

    dataset_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("benchmark_search_documents.dataset_id", ondelete="CASCADE"),
        primary_key=True,
    )
    chunk: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    words: Mapped[str] = mapped_column(sa.Text, nullable=False)


class SearchV2Revision(Base):
    """One writer's share of the durable search counters, reusable after commit."""

    __tablename__ = "search_v2_revisions"

    id: Mapped[int] = mapped_column(sa.BigInteger, sa.Identity(), primary_key=True)
    content_generation: Mapped[int] = mapped_column(sa.BigInteger)
    access_generation: Mapped[int] = mapped_column(sa.BigInteger)


class SearchV2IndexVersion(Base):
    """One published pair, ordered by content generation within its format."""

    __tablename__ = "search_v2_index_versions"
    __table_args__ = (
        digest_check("manifest_digest"),
        digest_check("artifact_digest"),
        digest_check("taxonomy_version"),
        sa.Index(
            "ix_search_v2_index_versions_latest",
            "schema_version",
            "normalizer_version",
            "taxonomy_version",
            "content_generation",
            "built_at",
            "manifest_digest",
        ),
    )

    manifest_digest: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    artifact_digest: Mapped[str] = mapped_column(sa.Text)
    schema_version: Mapped[int] = mapped_column(sa.Integer)
    normalizer_version: Mapped[int] = mapped_column(sa.Integer)
    taxonomy_version: Mapped[str] = mapped_column(sa.Text)
    content_generation: Mapped[int] = mapped_column(sa.BigInteger)
    access_generation: Mapped[int] = mapped_column(sa.BigInteger)
    benchmark_count: Mapped[int] = mapped_column(sa.Integer)
    task_count: Mapped[int] = mapped_column(sa.Integer)
    membership_count: Mapped[int] = mapped_column(sa.Integer)
    unpacked_bytes: Mapped[int] = mapped_column(sa.BigInteger)
    built_at: Mapped[datetime] = mapped_column(Timestamp)


class BenchmarkSearchWord(Base):
    """One word's direct score and packed task hits in a publication."""

    __tablename__ = "benchmark_search_words"
    __table_args__ = (sa.Index("ix_benchmark_search_words_dataset", "dataset_id"),)

    word: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    dataset_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE"),
        primary_key=True,
    )
    direct_score: Mapped[int] = mapped_column(sa.SmallInteger)
    task_count: Mapped[int] = mapped_column(sa.Integer)
    best_score: Mapped[int] = mapped_column(sa.SmallInteger)
    hits: Mapped[str] = mapped_column(sa.Text)


class BenchmarkSearchFacet(Base):
    """One publication's facet counts and packed ordinals for an axis."""

    __tablename__ = "benchmark_search_facets"
    __table_args__ = (
        sa.Index("ix_benchmark_search_facets_axis", "axis", "dataset_id"),
    )

    dataset_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE"),
        primary_key=True,
    )
    axis: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    vals: Mapped[list[list[str | int | float]]] = mapped_column(JSONB)


class TaskSearchKeyed(Base):
    """Search text and facets for a task version outside current publications."""

    __tablename__ = "task_search_keyed"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("task_id", "digest"), ("tasks.task_id", "tasks.digest"), ondelete="CASCADE"
        ),
    )

    task_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    digest: Mapped[str] = mapped_column(sa.Text)
    name: Mapped[str] = mapped_column(sa.Text)
    title: Mapped[str] = mapped_column(sa.Text)
    search_text: Mapped[str] = mapped_column(sa.Text)
    facets: Mapped[dict[str, Any]] = mapped_column(JSONB)


class BenchmarkSearchStale(Base):
    """One durable publication rebuild mark that can survive withdrawal."""

    __tablename__ = "benchmark_search_stale"
    __table_args__ = (sa.Index("ix_benchmark_search_stale_dataset", "dataset_id"),)

    mark_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(always=True), primary_key=True
    )
    dataset_id: Mapped[UUID] = mapped_column(sa.Uuid)


class BenchmarkSearchDigest(Base):
    """Digest and update time of one publication's stored search projection."""

    __tablename__ = "benchmark_search_digests"

    dataset_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE"),
        primary_key=True,
    )
    digest: Mapped[str] = mapped_column(sa.Text)
    updated_at: Mapped[datetime] = mapped_column(
        Timestamp, server_default=sa.func.now()
    )
