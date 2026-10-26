"""Drop `comparison_reads.candidate_ids`: Analyze Metrics reads the stored board now, so
no live comparison selects rows or builds per-row metrics."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "601adf162373"
down_revision = "dc42a723095b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Drop the selected-row column; rows keyed the old way expire with their TTL."""
    op.drop_column("comparison_reads", "candidate_ids")


def downgrade() -> None:
    """Restore the nullable column; a restored read requests no selected rows."""
    op.add_column(
        "comparison_reads", sa.Column("candidate_ids", ARRAY(sa.Text()), nullable=True)
    )
