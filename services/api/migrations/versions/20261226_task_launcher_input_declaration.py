"""Reserve storage for a task version's launcher input declaration (STA-1687)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "95d8a3c47f26"
down_revision: str | None = "6b4d2e8a91c5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add optional launcher input declaration storage to task versions."""
    op.add_column(
        "tasks", sa.Column("launcher_input_declaration", JSONB(), nullable=True)
    )


def downgrade() -> None:
    """Drop the launcher input declaration column."""
    op.drop_column("tasks", "launcher_input_declaration")
