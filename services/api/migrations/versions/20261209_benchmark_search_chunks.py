"""Store each current benchmark's word set for the Library's one search over Zero.

Revision ID: c3f8a1d6b902. Revises: d9a5b3f82c14.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c3f8a1d6b902"
down_revision: str | Sequence[str] | None = "d9a5b3f82c14"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create `benchmark_search_documents` and its `benchmark_search_chunks`."""
    op.create_table(
        "benchmark_search_documents",
        sa.Column(
            "dataset_id",
            sa.Uuid,
            sa.ForeignKey(
                "canonical_dataset_publications.dataset_id", ondelete="CASCADE"
            ),
            primary_key=True,
        ),
        sa.Column("digest", sa.Text, nullable=False),
    )
    op.create_table(
        "benchmark_search_chunks",
        sa.Column(
            "dataset_id",
            sa.Uuid,
            sa.ForeignKey("benchmark_search_documents.dataset_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("chunk", sa.Integer, primary_key=True),
        sa.Column("words", sa.Text, nullable=False),
    )


def downgrade() -> None:
    """Drop both search word-set tables."""
    op.drop_table("benchmark_search_chunks")
    op.drop_table("benchmark_search_documents")
