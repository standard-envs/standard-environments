"""Keep each projected attempt's invented-claim assessment (ADR-0034 H1)."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "e7a4c19b2d50"
down_revision = "a512af7012c9"
branch_labels = None
depends_on = None

_COLUMNS = (
    ("invented_claim", sa.Boolean()),
    ("invented_claim_schema", sa.SmallInteger()),
    ("invented_claim_evidence", JSONB()),
)


def upgrade() -> None:
    """Add the nullable columns, no default and no backfill: a row projected before them
    stays unknown, as a report without the field is."""
    for name, kind in _COLUMNS:
        op.add_column("analysis_attempts", sa.Column(name, kind, nullable=True))


def downgrade() -> None:
    """Drop the columns again."""
    for name, _kind in reversed(_COLUMNS):
        op.drop_column("analysis_attempts", name)
