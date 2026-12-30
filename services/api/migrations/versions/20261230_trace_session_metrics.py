"""Add the running metrics of a live agent session (STA-1936)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "3f6d1c8a25e7"
down_revision: str | None = "881ae12f63b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2s'"


def upgrade() -> None:
    """Add a nullable column with no default, which rewrites and scans no row."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.add_column("trace_sessions", sa.Column("metrics", JSONB()))


def downgrade() -> None:
    """Drop the column and the totals in it."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.drop_column("trace_sessions", "metrics")
