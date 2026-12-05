"""Persist provider-observed plugin source displays for authorized Zero reads."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "c83b7a149d52"
down_revision = "c7e9a3d5f1b4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create safe source snapshots with a monotonically advanced revision."""
    op.create_table(
        "plugin_source_displays",
        sa.Column("plugin", sa.Text(), primary_key=True),
        sa.Column("view", JSONB(), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("revision > 0", name="revision_positive"),
    )


def downgrade() -> None:
    """Remove the snapshots while retaining canonical plugin trigger state."""
    op.drop_table("plugin_source_displays")
