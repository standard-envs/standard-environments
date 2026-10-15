"""Cache compact trace metrics independently of transcript bodies."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "f8b2d640a913"
down_revision = "e4a9c720b136"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create a disposable derived metric cache."""
    op.create_table(
        "trial_metric_projections",
        sa.Column(
            "trial_id",
            sa.Uuid(),
            sa.ForeignKey("trials.trial_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("source_revision", sa.Text(), nullable=False),
        sa.Column("extractor_version", sa.Integer(), nullable=False),
        sa.Column("document", JSONB(), nullable=False),
    )


def downgrade() -> None:
    """Remove derived metrics without touching evidence."""
    op.drop_table("trial_metric_projections")
