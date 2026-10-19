"""Compute usage amounts name the part they charge for (GPU by model, CPU, memory)."""

import sqlalchemy as sa
from alembic import op

revision = "a4c2f90b1d37"
down_revision = "e689f6cb0dec"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Allocated rows carry their part; billed rows read theirs from their bill line."""
    op.add_column("compute_usage_amounts", sa.Column("part", sa.Text(), nullable=True))


def downgrade() -> None:
    """Drop the column; allocated amounts read as one undivided share again."""
    op.drop_column("compute_usage_amounts", "part")
