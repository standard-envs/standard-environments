"""Keep who is renewing a saved sign-in while its provider answers (STA-1475)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c3f81d6a2b57"
down_revision: str | None = "f7c25b8e0d36"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2s'"


def upgrade() -> None:
    """Add one empty table; its foreign key locks `user_credentials`, which people
    write to."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.create_table(
        "credential_renewals",
        sa.Column(
            "credential_id",
            sa.Uuid(),
            sa.ForeignKey("user_credentials.credential_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("claim_id", sa.Uuid(), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    """Drop the claims; a renewal under way then finds none and saves nothing."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.drop_table("credential_renewals")
