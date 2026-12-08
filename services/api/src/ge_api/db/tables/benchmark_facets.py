"""Stored benchmark facet pairs and the marks that send a publication to rebuild."""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base


class BenchmarkFacetPair(Base):
    """One domain and capability a benchmark-visible member task of a publication
    carries; a missing axis is NULL (migration `20261114_benchmark_facet_pairs`)."""

    __tablename__ = "benchmark_facet_pairs"
    __table_args__ = (
        sa.Index(
            "uq_benchmark_facet_pairs",
            "dataset_id",
            "domain_key",
            "domain_label",
            "capability_key",
            "capability_label",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
    )

    pair_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(always=True), primary_key=True
    )
    dataset_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE"),
        nullable=False,
    )
    domain_key: Mapped[str | None] = mapped_column(sa.Text)
    domain_label: Mapped[str | None] = mapped_column(sa.Text)
    capability_key: Mapped[str | None] = mapped_column(sa.Text)
    capability_label: Mapped[str | None] = mapped_column(sa.Text)


class BenchmarkFacetCount(Base):
    """Distinct benchmark-visible member count per publication for one domain, one
    capability, or one pair (migration `20261203_benchmark_facet_counts`)."""

    __tablename__ = "benchmark_facet_counts"
    __table_args__ = (
        sa.CheckConstraint(
            "domain_key IS NOT NULL OR capability_key IS NOT NULL",
            name="axis_present",
        ),
        sa.CheckConstraint("task_count > 0", name="task_count_positive"),
        sa.Index(
            "uq_benchmark_facet_counts",
            "dataset_id",
            "domain_key",
            "capability_key",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
    )

    count_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(always=True), primary_key=True
    )
    dataset_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE"),
        nullable=False,
    )
    domain_key: Mapped[str | None] = mapped_column(sa.Text)
    capability_key: Mapped[str | None] = mapped_column(sa.Text)
    task_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)


class BenchmarkFacetStale(Base):
    """A publication a catalog write changed, written by the write's own trigger; the
    next rebuild deletes the marks it read and rebuilds those publications."""

    __tablename__ = "benchmark_facet_stale"

    mark_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(always=True), primary_key=True
    )
    dataset_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False, index=True)


class BenchmarkFacetCountStale(Base):
    """Counts-only stale mark written beside `benchmark_facet_stale` so an older
    release draining pair marks cannot hide stale `benchmark_facet_counts` rows."""

    __tablename__ = "benchmark_facet_count_stale"

    mark_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(always=True), primary_key=True
    )
    dataset_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False, index=True)


class BenchmarkFacetViewerOnlyCount(Base):
    """Per-key non-benchmark current member count by publication, letting Zero check
    viewer-only facet fallback via a PK lookup (migration `b4e9c1a7f206`)."""

    __tablename__ = "benchmark_facet_viewer_only_counts"
    __table_args__ = (
        sa.CheckConstraint("member_count > 0", name="member_count_positive"),
    )

    key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    dataset_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    member_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)


class BenchmarkFacetViewerOnlyStale(Base):
    """Stale mark for `benchmark_facet_viewer_only_counts`; survives older-API drains
    of pair/count marks and covers `task_keys` and publication `is_current` writes."""

    __tablename__ = "benchmark_facet_viewer_only_stale"

    mark_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(always=True), primary_key=True
    )
    dataset_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False, index=True)


class BenchmarkFacetSummary(Base):
    """One compact JSONB row per publication holding all distinct `(domain, capability)`
    pairs for Zero Library facets (migration `e1a7c4b8f903`)."""

    __tablename__ = "benchmark_facet_summaries"
    __table_args__ = (
        sa.CheckConstraint("jsonb_typeof(pairs) = 'array'", name="pairs_is_array"),
    )

    dataset_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE"),
        primary_key=True,
    )
    pairs: Mapped[list[list[str | None]]] = mapped_column(
        postgresql.JSONB, nullable=False
    )


class BenchmarkFacetSummaryStale(Base):
    """Summary-only stale mark written beside `benchmark_facet_stale` so an older
    release draining pair marks cannot hide stale `benchmark_facet_summaries` rows."""

    __tablename__ = "benchmark_facet_summary_stale"

    mark_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(always=True), primary_key=True
    )
    dataset_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False, index=True)
