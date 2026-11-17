"""Persist Cursor as a credential provider: a login file or an API key that
drives cursor-cli. Revision ID: c8e4a1d7b2f6. Revises: 7b4e2c9d1a63."""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "c8e4a1d7b2f6"
down_revision: str | None = "7b4e2c9d1a63"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add 'cursor' outside the transaction, so registration can use it at once."""
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE credential_provider ADD VALUE IF NOT EXISTS 'cursor'")


def downgrade() -> None:
    """Refused while Cursor credentials exist; 'cursor' stays a label (no DROP VALUE)."""
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM user_credentials WHERE provider::text = 'cursor') THEN
            RAISE EXCEPTION 'cannot downgrade: Cursor credentials exist';
          END IF;
        END $$
        """
    )
