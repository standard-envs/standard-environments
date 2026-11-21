"""Track confirmed SE key minting on se_key_access.minted_at.
Revision ID: 4b7d2e8f1c3a."""

import sqlalchemy as sa
from alembic import op

revision = "4b7d2e8f1c3a"
down_revision = "9a3c7e51d2f4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add nullable se_key_access.minted_at and backfill only from matching SE
    gateway_call_records."""
    op.add_column(
        "se_key_access",
        sa.Column("minted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute(
        sa.text(
            "UPDATE se_key_access s "
            "SET minted_at = c.first_seen "
            "FROM ("
            "SELECT user_id, se_key_prefix, "
            "MIN(COALESCE(started_at, created_at)) AS first_seen "
            "FROM gateway_call_records "
            "WHERE key_kind = 'se' AND se_key_prefix IS NOT NULL "
            "GROUP BY user_id, se_key_prefix"
            ") c "
            "WHERE s.user_id = c.user_id "
            "AND s.prefix = c.se_key_prefix "
            "AND s.released_at IS NULL "
            "AND s.minted_at IS NULL"
        )
    )


def downgrade() -> None:
    """Drop se_key_access.minted_at transactionally."""
    op.drop_column("se_key_access", "minted_at")
