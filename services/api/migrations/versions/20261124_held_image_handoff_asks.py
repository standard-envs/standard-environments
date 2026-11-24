"""Keep an owed held-image handoff until the dispatcher completes it."""

import sqlalchemy as sa
from alembic import op

revision = "56b0c2d7e491"
down_revision = "acc7f3817f7a"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the queue of owed held-image handoffs, removed when answered."""
    op.create_table(
        "held_image_handoff_asks",
        sa.Column(
            "ask_id", sa.BigInteger(), sa.Identity(always=True), primary_key=True
        ),
        sa.Column("deployment", sa.Text(), nullable=False),
        sa.Column("group_key", sa.Text(), nullable=False),
    )
    op.create_index(
        "ix_held_image_handoff_asks_deployment_group",
        "held_image_handoff_asks",
        ["deployment", "group_key"],
    )


def downgrade() -> None:
    """Drop the pending held-image handoff queue."""
    op.drop_table("held_image_handoff_asks")
