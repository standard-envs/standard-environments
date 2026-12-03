"""Add `writer_version` to the leaderboard totals, so rows older pods wrote read as
unstored once the builds fold them (STA-155). Revision ID: 21667f106a41."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "21667f106a41"
down_revision: str | Sequence[str] | None = "b459c0cfaf31"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Every existing row, and each row an older pod writes, takes 1, which the start
    pass reads as unstored and stores whole; no delete is needed."""
    op.add_column(
        "leaderboard_task_totals",
        sa.Column(
            "writer_version", sa.SmallInteger(), nullable=False, server_default="1"
        ),
    )


def downgrade() -> None:
    """The older code names no writer version."""
    op.drop_column("leaderboard_task_totals", "writer_version")
