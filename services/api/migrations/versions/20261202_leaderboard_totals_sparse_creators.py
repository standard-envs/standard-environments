"""Keep a creator's leaderboard totals only where their pool differs (STA-254).

Revision ID: 52c4c2f8bd0e.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "52c4c2f8bd0e"
down_revision: str | Sequence[str] | None = "8c3e1a5d9f42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Drop every creator row; the start pass stores each creator's private families,
    and readers fall back to the community row elsewhere."""
    op.execute("DELETE FROM leaderboard_task_totals WHERE creator <> ''")


def downgrade() -> None:
    """Drop the sparse creator rows too, since the older start pass stores only rowless
    creators whole and would take a sparse one as stored."""
    op.execute("DELETE FROM leaderboard_task_totals WHERE creator <> ''")
