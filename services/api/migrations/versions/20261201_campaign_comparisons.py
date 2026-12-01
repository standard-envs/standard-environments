"""Store the shared campaign comparison and its pending build generation."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "a3b7d01f9e26"
down_revision: str | Sequence[str] | None = "d2f7a9c4e6b1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the stored comparison and its pending fields."""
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
