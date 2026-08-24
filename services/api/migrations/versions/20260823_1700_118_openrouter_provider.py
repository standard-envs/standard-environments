"""118 S1: persist OpenRouter as a distinct credential provider.

Revision ID: 118a1b2c3d4e
Revises: 109a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "118a1b2c3d4e"
down_revision: str | None = "109a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # A newly added PostgreSQL enum value cannot be used until the transaction
    # adding it commits. Registration may begin immediately after this revision,
    # so make that commit boundary explicit rather than migration-runner-specific.
    with op.get_context().autocommit_block():
        op.execute(
            "ALTER TYPE credential_provider ADD VALUE IF NOT EXISTS 'openrouter'"
        )


def downgrade() -> None:
    # PostgreSQL has no safe DROP VALUE. Never rewrite credential rows or rebuild
    # their enum implicitly: live OpenRouter provenance makes this downgrade
    # lossy, while an unused additive label is harmless at the parent revision.
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM user_credentials WHERE provider::text = 'openrouter'
          ) THEN
            RAISE EXCEPTION 'cannot downgrade: OpenRouter credentials exist';
          END IF;
        END $$
        """
    )
