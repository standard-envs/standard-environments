"""Date every committed probe of an endpoint, failed ones included, so an older probe
cannot overwrite a newer one's outcome. Revision ID: 541e119e77a0."""

import sqlalchemy as sa
from alembic import op

revision = "541e119e77a0"
down_revision = "0fe4b2a49b67"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add one nullable timestamp (no table rewrite); a row probed before it reads null,
    which no prior probe counts as newer."""
    op.add_column(
        "model_endpoints",
        sa.Column("probed_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    """Drop the column; the older code sees only a newer successful probe."""
    op.drop_column("model_endpoints", "probed_at")
