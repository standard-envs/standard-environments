"""A Linear personal API key is a credential: the first service provider in the vault.
Revision ID: e7c4b2a9d108. Revises: 6b4d2e8a91c5."""

from collections.abc import Sequence

from alembic import op

revision: str = "e7c4b2a9d108"
down_revision: str | Sequence[str] | None = "6b4d2e8a91c5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the provider label in autocommit mode so the label commits immediately."""
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE credential_provider ADD VALUE IF NOT EXISTS 'linear'")


def downgrade() -> None:
    """Refused while Linear credentials exist; Postgres has no DROP VALUE."""
    # bounded: Read-only EXISTS check. No rows change.
    op.execute(
        """
        DO $$
        BEGIN
          IF EXISTS (
            SELECT 1 FROM user_credentials WHERE provider::text = 'linear'
          ) THEN
            RAISE EXCEPTION 'cannot downgrade: Linear credentials exist';
          END IF;
        END $$;
        """
    )
