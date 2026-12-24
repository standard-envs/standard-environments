"""Take the end date off live workflow keys made on the 90-day default (ADR-0013).

Traces sent with such a key would stop on that date. A key given another length keeps
its own."""

from alembic import op

revision = "c3d58f1a7e40"
down_revision = "e7a2c94d1b06"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Clear `expires_at` on live workflow keys that were made for 90 days."""
    # bounded: 1 key on production (2026-12-24 22:07Z)
    op.execute(
        """UPDATE api_keys SET expires_at = NULL
        WHERE workflow_id IS NOT NULL AND revoked_at IS NULL AND expires_at > now()
          AND round(extract(epoch FROM expires_at - created_at) / 86400) = 90"""
    )


def downgrade() -> None:
    """Nothing: the keys stay valid until revoked, as a key could be before."""
