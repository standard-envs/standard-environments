"""Add nullable deployment, execution, and look_at columns to trace_groups."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e4b1c8a9d2f6"
down_revision: str | None = "7e37fc4bba18"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add worker dispatch and zero-polling wake columns to trace_groups."""
    op.add_column("trace_groups", sa.Column("deployment", sa.Text(), nullable=True))
    op.add_column("trace_groups", sa.Column("execution", sa.Text(), nullable=True))
    op.add_column(
        "trace_groups",
        sa.Column("look_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    """Remove worker dispatch and wake columns from trace_groups."""
    op.drop_column("trace_groups", "look_at")
    op.drop_column("trace_groups", "execution")
    op.drop_column("trace_groups", "deployment")
