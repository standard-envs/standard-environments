"""Store per-publication single-select facet task counts for Zero Library filters.

Revision ID: a7c4e9b2d108. Revises: f3b0a41d8e92.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a7c4e9b2d108"
down_revision: str | None = "f3b0a41d8e92"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MARK_BOTH = """
CREATE OR REPLACE FUNCTION mark_benchmark_facets_stale(dataset_ids uuid[]) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF cardinality(dataset_ids) > 0 THEN
        INSERT INTO benchmark_facet_stale (dataset_id)
        SELECT DISTINCT marked FROM unnest(dataset_ids) AS marked
        WHERE NOT EXISTS (
            SELECT 1 FROM benchmark_facet_stale
            WHERE dataset_id = marked
            FOR KEY SHARE SKIP LOCKED
        );
        INSERT INTO benchmark_facet_count_stale (dataset_id)
        SELECT DISTINCT marked FROM unnest(dataset_ids) AS marked
        WHERE NOT EXISTS (
            SELECT 1 FROM benchmark_facet_count_stale
            WHERE dataset_id = marked
            FOR KEY SHARE SKIP LOCKED
        );
        PERFORM pg_notify('site_counts', '');
    END IF;
END;
$$;
"""

_MARK_PAIRS_ONLY = """
CREATE OR REPLACE FUNCTION mark_benchmark_facets_stale(dataset_ids uuid[]) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF cardinality(dataset_ids) > 0 THEN
        INSERT INTO benchmark_facet_stale (dataset_id)
        SELECT DISTINCT marked FROM unnest(dataset_ids) AS marked
        WHERE NOT EXISTS (
            SELECT 1 FROM benchmark_facet_stale
            WHERE dataset_id = marked
            FOR KEY SHARE SKIP LOCKED
        );
        PERFORM pg_notify('site_counts', '');
    END IF;
END;
$$;
"""


def upgrade() -> None:
    """Create `benchmark_facet_counts`, its stale-mark table, and build stamp."""
    op.create_table(
        "benchmark_facet_counts",
        sa.Column(
            "count_id",
            sa.BigInteger,
            sa.Identity(always=True),
            primary_key=True,
        ),
        sa.Column(
            "dataset_id",
            sa.Uuid,
            sa.ForeignKey(
                "canonical_dataset_publications.dataset_id", ondelete="CASCADE"
            ),
            nullable=False,
        ),
        sa.Column("domain_key", sa.Text),
        sa.Column("capability_key", sa.Text),
        sa.Column("task_count", sa.Integer, nullable=False),
        sa.CheckConstraint(
            "domain_key IS NOT NULL OR capability_key IS NOT NULL",
            name="axis_present",
        ),
        sa.CheckConstraint(
            "task_count > 0",
            name="task_count_positive",
        ),
    )
    op.create_index(
        "uq_benchmark_facet_counts",
        "benchmark_facet_counts",
        ["dataset_id", "domain_key", "capability_key"],
        unique=True,
        postgresql_nulls_not_distinct=True,
    )
    op.create_table(
        "benchmark_facet_count_stale",
        sa.Column(
            "mark_id",
            sa.BigInteger,
            sa.Identity(always=True),
            primary_key=True,
        ),
        sa.Column("dataset_id", sa.Uuid, nullable=False),
    )
    op.create_index(
        "ix_benchmark_facet_count_stale_dataset_id",
        "benchmark_facet_count_stale",
        ["dataset_id"],
    )
    op.execute(_MARK_BOTH)
    # Last, so the lock blocking readers of `site_counts` is held only until commit.
    op.add_column("site_counts", sa.Column("facet_counts_taxonomy_version", sa.Text))
    op.execute("SELECT pg_notify('site_counts', '')")


def downgrade() -> None:
    """Restore pair-only stale marking and drop the counts table and build stamp."""
    op.execute(_MARK_PAIRS_ONLY)
    op.drop_column("site_counts", "facet_counts_taxonomy_version")
    op.drop_table("benchmark_facet_count_stale")
    op.drop_table("benchmark_facet_counts")
