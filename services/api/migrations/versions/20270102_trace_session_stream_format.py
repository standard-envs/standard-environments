"""Add a nullable stream format to workflow sessions (STA-2158)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b92f7c61a504"
down_revision: str | None = "e38f2a6c91b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the format without changing existing rows."""
    op.add_column("trace_sessions", sa.Column("stream_format", sa.Text()))


def downgrade() -> None:
    """Remove the format column."""
    op.drop_column("trace_sessions", "stream_format")
