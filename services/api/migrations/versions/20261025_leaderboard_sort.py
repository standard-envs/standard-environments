"""A stored comparison read keeps the leaderboard sort its viewer chose, so the
preparer rebuilds that order. Revision ID: e7c3a91d5b20."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "e7c3a91d5b20"
down_revision = "c4f1a8e93b27"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the nullable `sort`; every existing read keeps rank order."""
    op.add_column(
        "comparison_reads",
        sa.Column("sort", postgresql.ARRAY(sa.Text()), nullable=True),
    )


def downgrade() -> None:
    """Drop `sort`; reads stored with one expire unrenewed under the older code."""
    op.drop_column("comparison_reads", "sort")
