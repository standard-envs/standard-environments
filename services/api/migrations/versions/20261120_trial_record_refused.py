"""Mark a trial-record copy its run's stored rows refused, so it is not retried.
Revision ID: 8b1d6e42f0c5."""

import sqlalchemy as sa
from alembic import op

revision = "8b1d6e42f0c5"
down_revision = "4f8c2e19a7b3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add one boolean with a constant default, a catalog change with no table rewrite.
    Every copy kept before it reads false, so the next worker start tries it once."""
    op.add_column(
        "trial_records",
        sa.Column("refused", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    """Drop the column; the older code retries a refused copy at every worker start."""
    op.drop_column("trial_records", "refused")
