"""Preserve the operator and time for new documentation decisions."""

import sqlalchemy as sa
from alembic import op

revision = "b5d3a9f728e1"
down_revision = "09c37f5a812d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add nullable audit snapshots without guessing historical decisions."""
    op.create_index(
        "ix_doc_proposals_author_created_at",
        "doc_proposals",
        ["author_id", "created_at"],
    )
    op.add_column("doc_proposals", sa.Column("decided_by", sa.Text(), nullable=True))
    op.add_column(
        "doc_proposals", sa.Column("decided_by_name", sa.Text(), nullable=True)
    )
    op.add_column(
        "doc_proposals",
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    """Remove decision snapshots while retaining proposals."""
    op.drop_index("ix_doc_proposals_author_created_at", table_name="doc_proposals")
    op.drop_column("doc_proposals", "decided_at")
    op.drop_column("doc_proposals", "decided_by_name")
    op.drop_column("doc_proposals", "decided_by")
