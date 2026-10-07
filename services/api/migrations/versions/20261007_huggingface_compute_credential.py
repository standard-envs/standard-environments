"""A Hugging Face token is a credential: the first compute provider in the vault.
Revision ID: f3b8a6d1c047. Revises: e7a41c9d2b58."""

from collections.abc import Sequence

from alembic import op

revision: str = "f3b8a6d1c047"
down_revision: str | Sequence[str] | None = "e7a41c9d2b58"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the provider label; `ADD VALUE` cannot run inside a transaction."""
    with op.get_context().autocommit_block():
        op.execute(
            "ALTER TYPE credential_provider ADD VALUE IF NOT EXISTS 'huggingface'"
        )


def downgrade() -> None:
    """Refused while Hugging Face credentials exist; the label stays, since
    Postgres has no DROP VALUE (as 460 left 'deepseek')."""
    op.execute(
        """
        DO $$
        BEGIN
          IF EXISTS (
            SELECT 1 FROM user_credentials WHERE provider::text = 'huggingface'
          ) THEN
            RAISE EXCEPTION 'cannot downgrade: Hugging Face credentials exist';
          END IF;
        END $$;
        """
    )
