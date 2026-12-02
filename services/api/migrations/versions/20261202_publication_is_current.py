"""Store `is_current` on canonical publications for Zero Library reads (STA-222).
Revision ID: 8c3e1a5d9f42. Revises: c7b82a30e491."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "8c3e1a5d9f42"
down_revision: str | None = "c7b82a30e491"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CURRENT_INDEX = "uq_canonical_dataset_publications_current_name"

_BACKFILL_SQL = """
UPDATE canonical_dataset_publications
SET is_current = TRUE
WHERE dataset_id IN (
    SELECT DISTINCT ON (name) dataset_id
    FROM canonical_dataset_publications
    ORDER BY name, created_at DESC, dataset_id DESC
)
"""


def upgrade() -> None:
    """Add `is_current`, backfill newest per name, and add partial unique index."""
    # Review note: `server_default=false` avoids 23505 on any pre-deploy re-publish,
    # and no AFTER INSERT trigger updates prior rows because taking a row lock on the
    # prior publication before `lock_families` would deadlock `publication_ranking.py`.
    op.add_column(
        "canonical_dataset_publications",
        sa.Column(
            "is_current",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.execute(_BACKFILL_SQL)
    op.create_index(
        _CURRENT_INDEX,
        "canonical_dataset_publications",
        ["name"],
        unique=True,
        postgresql_where=sa.text("is_current"),
    )


def downgrade() -> None:
    """Drop the current-name partial unique index and `is_current` column."""
    op.drop_index(_CURRENT_INDEX, table_name="canonical_dataset_publications")
    op.drop_column("canonical_dataset_publications", "is_current")
