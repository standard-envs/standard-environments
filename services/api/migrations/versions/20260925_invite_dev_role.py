"""Invite friends: a `dev` role the owner grants, with admin reach and no owner rights.
Revision ID: 470a1b2c3d4e. Revises: 0a0bcd627c72."""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "470a1b2c3d4e"
down_revision: str | None = "0a0bcd627c72"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE role ADD VALUE IF NOT EXISTS 'dev' BEFORE 'admin'")


def downgrade() -> None:
    """Refused while anyone holds `dev`; the label stays (no DROP VALUE), as 460 did."""
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM users WHERE role::text = 'dev') THEN
            RAISE EXCEPTION 'cannot downgrade: users hold the dev role';
          END IF;
        END $$
        """
    )
