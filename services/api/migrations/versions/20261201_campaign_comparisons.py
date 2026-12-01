"""Store the shared campaign comparison and its pending build generation."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

revision: str = "a3b7d01f9e26"
down_revision: str | Sequence[str] | None = "e8a4c1d9f302"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create stored comparisons and let the follow queue carry label changes."""
    op.add_column(
        "campaign_follow_asks",
        sa.Column(
            "comparison_configs", ARRAY(sa.Text()), server_default="{}", nullable=False
        ),
    )
    op.create_table(
        "campaign_comparisons",
        sa.Column(
            "campaign_id",
            sa.Uuid(),
            sa.ForeignKey("campaigns.campaign_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("payload", JSONB()),
        sa.Column("computed_at", sa.DateTime(timezone=True)),
        sa.Column("generation", sa.BigInteger(), server_default="1", nullable=False),
        sa.Column("pending", sa.Boolean(), server_default=sa.true(), nullable=False),
    )


def downgrade() -> None:
    """Remove stored comparisons and any pending builds."""
    op.drop_table("campaign_comparisons")
    op.drop_column("campaign_follow_asks", "comparison_configs")
