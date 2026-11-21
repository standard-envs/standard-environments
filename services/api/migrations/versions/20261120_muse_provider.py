"""Persist Meta as a credential provider: an API key that drives muse-code.
Revision ID: e5c9d1f3b7a2. Revises: 9a3c7e51d2f4."""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "e5c9d1f3b7a2"
down_revision: str | None = "9a3c7e51d2f4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add 'meta' outside the transaction, so registration can use it at once."""
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE credential_provider ADD VALUE IF NOT EXISTS 'meta'")


def downgrade() -> None:
    """Refused while Meta credentials exist; 'meta' stays a label (no DROP VALUE)."""
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM user_credentials WHERE provider::text = 'meta') THEN
            RAISE EXCEPTION 'cannot downgrade: Meta credentials exist';
          END IF;
        END $$
        """
    )
