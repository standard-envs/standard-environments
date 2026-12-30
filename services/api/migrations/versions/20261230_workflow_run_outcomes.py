"""Keep workflow-supplied outcomes on a run (STA-1940)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "e19c7d0a3f26"
down_revision: str | None = "1952a1b4c7d0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2s'"


def upgrade() -> None:
    """Add a nullable report without rewriting existing runs."""
    # bounded: lock_timeout limits the wait for the table lock.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.add_column("trace_runs", sa.Column("outcomes", JSONB()))


def downgrade() -> None:
    """Remove the reports."""
    # bounded: lock_timeout limits the wait for the table lock.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.drop_column("trace_runs", "outcomes")
