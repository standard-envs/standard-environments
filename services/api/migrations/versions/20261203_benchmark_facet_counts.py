"""Store per-publication single-select facet task counts for Zero Library filters.

Revision ID: a7c4e9b2d108. Revises: fd5f1ad19b45.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a7c4e9b2d108"
down_revision: str | None = "fd5f1ad19b45"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create `benchmark_facet_counts` and its `site_counts` build stamp."""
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
    # Last, so the lock blocking readers of `site_counts` is held only until commit.
    op.add_column("site_counts", sa.Column("facet_counts_taxonomy_version", sa.Text))
    op.execute("SELECT pg_notify('site_counts', '')")


def downgrade() -> None:
    """Drop the build stamp and stored facet counts table."""
    op.drop_column("site_counts", "facet_counts_taxonomy_version")
    op.drop_table("benchmark_facet_counts")
