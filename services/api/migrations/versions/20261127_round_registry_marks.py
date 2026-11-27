"""Add the round registry's marks and seed one per dataset with tasks, so the first
sweep after deploy registers each once. Revision ID: 3c5e91a7d2b4."""

import sqlalchemy as sa
from alembic import op

revision = "3c5e91a7d2b4"
down_revision = "b4e8a1c72d09"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create `round_registry_marks` and mark every dataset that has tasks once."""
    op.create_table(
        "round_registry_marks",
        sa.Column(
            "mark_id",
            sa.BigInteger(),
            sa.Identity(always=True),
            primary_key=True,
        ),
        sa.Column("dataset_id", sa.Uuid(), nullable=False),
        sa.Column(
            "marked_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.execute(
        "INSERT INTO round_registry_marks (dataset_id)"
        " SELECT DISTINCT dataset_id FROM canonical_dataset_tasks"
    )


def downgrade() -> None:
    """Drop the marks; the sweep then registers every dataset again, as before."""
    op.drop_table("round_registry_marks")
