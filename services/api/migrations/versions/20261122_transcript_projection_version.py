"""Version the stored transcript projection so a changed fold refreshes.

Revision ID: 7c2d4e8a1b6f. Revises: c54b2a7e190f.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "7c2d4e8a1b6f"
down_revision: str | None = "c54b2a7e190f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Mark every stored row as version 1; the next read refreshes it."""
    op.add_column(
        "trial_transcript_projections",
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
    )


def downgrade() -> None:
    """Drop the version; stored projections keep their documents."""
    op.drop_column("trial_transcript_projections", "version")
