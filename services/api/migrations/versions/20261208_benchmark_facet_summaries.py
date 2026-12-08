"""Store one compact facet-pair summary row per publication for Zero Library reads.

Revision ID: e1a7c4b8f903. Revises: 6d2f8b41c9e5.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e1a7c4b8f903"
down_revision: str | Sequence[str] | None = "6d2f8b41c9e5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Bounded lock wait matching `MIGRATION_LOCK_TIMEOUT_SECONDS` (2 s).
_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2s'"

_MARK_ALL_WITH_SUMMARY = """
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
        INSERT INTO benchmark_facet_summary_stale (dataset_id)
        SELECT DISTINCT marked FROM unnest(dataset_ids) AS marked
        WHERE NOT EXISTS (
            SELECT 1 FROM benchmark_facet_summary_stale
            WHERE dataset_id = marked
            FOR KEY SHARE SKIP LOCKED
        );
        INSERT INTO benchmark_facet_viewer_only_stale (dataset_id)
        SELECT DISTINCT marked FROM unnest(dataset_ids) AS marked
        WHERE NOT EXISTS (
            SELECT 1 FROM benchmark_facet_viewer_only_stale
            WHERE dataset_id = marked
            FOR KEY SHARE SKIP LOCKED
        );
        PERFORM pg_notify('site_counts', '');
    END IF;
END;
$$;
"""

_MARK_WITHOUT_SUMMARY = """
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
        INSERT INTO benchmark_facet_viewer_only_stale (dataset_id)
        SELECT DISTINCT marked FROM unnest(dataset_ids) AS marked
        WHERE NOT EXISTS (
            SELECT 1 FROM benchmark_facet_viewer_only_stale
            WHERE dataset_id = marked
            FOR KEY SHARE SKIP LOCKED
        );
        PERFORM pg_notify('site_counts', '');
    END IF;
END;
$$;
"""

_MEMBER_STALE_WITH_SUMMARY = """
CREATE OR REPLACE FUNCTION mark_member_facets_stale() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        PERFORM mark_benchmark_facets_stale(ARRAY(SELECT dataset_id FROM new_rows));
    ELSIF TG_OP = 'DELETE' THEN
        PERFORM mark_benchmark_facets_stale(ARRAY(SELECT dataset_id FROM old_rows));
    ELSIF TG_OP = 'UPDATE' THEN
        PERFORM mark_benchmark_facets_stale(ARRAY(
            SELECT dataset_id FROM old_rows UNION SELECT dataset_id FROM new_rows
        ));
    ELSE
        PERFORM mark_benchmark_facets_stale(ARRAY(
            SELECT DISTINCT dataset_id FROM benchmark_facet_pairs
            UNION
            SELECT DISTINCT dataset_id FROM benchmark_facet_counts
            UNION
            SELECT DISTINCT dataset_id FROM benchmark_facet_summaries
            UNION
            SELECT DISTINCT dataset_id FROM benchmark_facet_viewer_only_counts
        ));
    END IF;
    RETURN NULL;
END;
$$;
"""

_MEMBER_STALE_WITHOUT_SUMMARY = """
CREATE OR REPLACE FUNCTION mark_member_facets_stale() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        PERFORM mark_benchmark_facets_stale(ARRAY(SELECT dataset_id FROM new_rows));
    ELSIF TG_OP = 'DELETE' THEN
        PERFORM mark_benchmark_facets_stale(ARRAY(SELECT dataset_id FROM old_rows));
    ELSIF TG_OP = 'UPDATE' THEN
        PERFORM mark_benchmark_facets_stale(ARRAY(
            SELECT dataset_id FROM old_rows UNION SELECT dataset_id FROM new_rows
        ));
    ELSE
        PERFORM mark_benchmark_facets_stale(ARRAY(
            SELECT DISTINCT dataset_id FROM benchmark_facet_pairs
            UNION
            SELECT DISTINCT dataset_id FROM benchmark_facet_counts
            UNION
            SELECT DISTINCT dataset_id FROM benchmark_facet_viewer_only_counts
        ));
    END IF;
    RETURN NULL;
END;
$$;
"""


def upgrade() -> None:
    """Create `benchmark_facet_summaries`, its stale-mark table, and build stamp."""
    op.create_table(
        "benchmark_facet_summaries",
        sa.Column(
            "dataset_id",
            sa.Uuid,
            sa.ForeignKey(
                "canonical_dataset_publications.dataset_id", ondelete="CASCADE"
            ),
            primary_key=True,
        ),
        sa.Column("pairs", postgresql.JSONB, nullable=False),
        sa.CheckConstraint("jsonb_typeof(pairs) = 'array'", name="pairs_is_array"),
    )
    op.create_table(
        "benchmark_facet_summary_stale",
        sa.Column(
            "mark_id",
            sa.BigInteger,
            sa.Identity(always=True),
            primary_key=True,
        ),
        sa.Column("dataset_id", sa.Uuid, nullable=False),
    )
    op.create_index(
        "ix_benchmark_facet_summary_stale_dataset_id",
        "benchmark_facet_summary_stale",
        ["dataset_id"],
    )
    # bounded: DDL only; updates `mark_benchmark_facets_stale` and touches no rows.
    op.execute(_MARK_ALL_WITH_SUMMARY)
    # bounded: DDL only; updates `mark_member_facets_stale` and touches no rows.
    op.execute(_MEMBER_STALE_WITH_SUMMARY)
    # bounded: sets session-local lock_timeout before ALTER TABLE on `site_counts`.
    op.execute(_LOCK_TIMEOUT_SQL)
    # Last, so the lock blocking readers of `site_counts` is held only until commit.
    op.add_column(
        "site_counts", sa.Column("facet_summaries_taxonomy_version", sa.Text)
    )
    # bounded: emits one LISTEN/NOTIFY wake on `site_counts`; touches no rows.
    op.execute("SELECT pg_notify('site_counts', '')")


def downgrade() -> None:
    """Restore prior stale functions and drop summary tables and build stamp."""
    # bounded: sets session-local lock_timeout before ALTER TABLE on `site_counts`.
    op.execute(_LOCK_TIMEOUT_SQL)
    # bounded: DDL only; restores prior `mark_member_facets_stale`.
    op.execute(_MEMBER_STALE_WITHOUT_SUMMARY)
    # bounded: DDL only; restores prior `mark_benchmark_facets_stale`.
    op.execute(_MARK_WITHOUT_SUMMARY)
    op.drop_column("site_counts", "facet_summaries_taxonomy_version")
    op.drop_table("benchmark_facet_summary_stale")
    op.drop_table("benchmark_facet_summaries")
