"""Keep verified eval inputs bound to an ended run (STA-2130)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "a7c4e18b2d5f"
down_revision: str | None = "4d2c9b7ea615"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2s'"


def upgrade() -> None:
    """Add a nullable eval-inputs column without rewriting existing runs."""
    # bounded: lock_timeout limits the wait for the table lock.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.add_column("trace_runs", sa.Column("eval_inputs", JSONB()))


def downgrade() -> None:
    """Remove the eval-inputs column."""
    # bounded: lock_timeout limits the wait for the table lock.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.drop_column("trace_runs", "eval_inputs")
