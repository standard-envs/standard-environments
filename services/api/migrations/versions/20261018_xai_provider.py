"""Persist xAI as a credential provider: a `grok login` session file that drives
grok-build on a Grok subscription. Revision ID: 9e1a2b3c4d5f. Revises: e689f6cb0dec."""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "9e1a2b3c4d5f"
down_revision: str | None = "e689f6cb0dec"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add 'xai' outside the transaction, so registration can use it at once."""
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE credential_provider ADD VALUE IF NOT EXISTS 'xai'")


def downgrade() -> None:
    """Refused while xAI credentials exist; 'xai' stays a label (no DROP VALUE)."""
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM user_credentials WHERE provider::text = 'xai') THEN
            RAISE EXCEPTION 'cannot downgrade: xAI credentials exist';
          END IF;
        END $$
        """
    )
