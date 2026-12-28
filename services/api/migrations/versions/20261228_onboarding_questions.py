"""Keep two optional sign-up answers on the account and its private profile."""

import sqlalchemy as sa
from alembic import op

revision: str = "7da1c03b85f2"
down_revision: str = "6b3d9f12a4e8"
branch_labels = None
depends_on = None

_TABLES = ("users", "account_profile_rows")
_COLUMNS = (
    ("building", sa.Text),
    ("heard_about", sa.Text),
    ("onboarding_pending", sa.Boolean),
)
_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2s'"


def upgrade() -> None:
    """Leave existing accounts unprompted with NULL in every new column."""
    # bounded: the transaction stops if it waits too long for a table lock.
    op.execute(_LOCK_TIMEOUT_SQL)
    for table in _TABLES:
        for name, kind in _COLUMNS:
            op.add_column(table, sa.Column(name, kind(), nullable=True))


def downgrade() -> None:
    """Remove the two answers and prompt state from both rows."""
    # bounded: use the same transaction-local lock timeout on downgrade.
    op.execute(_LOCK_TIMEOUT_SQL)
    for table in _TABLES:
        for name, _ in _COLUMNS:
            op.drop_column(table, name)
