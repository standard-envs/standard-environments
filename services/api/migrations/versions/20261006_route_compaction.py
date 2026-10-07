"""A run's route records whether its agents were told to compact against the model's
context window. Revision ID: f1c62d8a3e47. Revises: e7a41c9d2b58."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f1c62d8a3e47"
down_revision: str | Sequence[str] | None = "e7a41c9d2b58"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the switch, off for every existing route: none sent a compaction setting."""
    op.add_column(
        "job_gateway_routes",
        sa.Column(
            "compaction", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )


def downgrade() -> None:
    """Drop the switch; a run then reads as having sent no compaction setting."""
    op.drop_column("job_gateway_routes", "compaction")
