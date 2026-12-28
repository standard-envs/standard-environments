"""Drop the launcher input declaration column, which no task version used (STA-1736)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "b7e15c9d2a64"
down_revision: str | None = "f4c82d1a9b37"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Drop the empty column, which no class maps."""
    op.drop_column("tasks", "launcher_input_declaration")


def downgrade() -> None:
    """Add the empty column back as 95d8a3c47f26 made it."""
    op.add_column(
        "tasks", sa.Column("launcher_input_declaration", JSONB(), nullable=True)
    )
