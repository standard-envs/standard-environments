"""Admin keys: a credential kind that reads billing, an API key's link to its admin
key, and each credential's last Check usage answer."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "a7d1c3e5f9b2"
down_revision = "525956acc6d6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the kind before a save can use it, then the link and the stored reads."""
    # A new enum value is unusable until the transaction that adds it commits.
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE credential_kind ADD VALUE IF NOT EXISTS 'admin_key'")
    op.add_column(
        "user_credentials",
        sa.Column("admin_credential_id", sa.Uuid(), nullable=True),
    )
    op.create_foreign_key(
        op.f("fk_user_credentials_admin_credential_id"),
        "user_credentials",
        "user_credentials",
        ["admin_credential_id"],
        ["credential_id"],
        ondelete="SET NULL",
    )
    op.create_index(
        op.f("ix_user_credentials_admin_credential_id"),
        "user_credentials",
        ["admin_credential_id"],
    )
    op.create_table(
        "credential_usage_reads",
        sa.Column("credential_id", sa.Uuid(), nullable=False),
        sa.Column("fingerprint", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column(
            "windows",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("balance", postgresql.JSONB(), nullable=True),
        sa.Column("spent", postgresql.JSONB(), nullable=True),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["credential_id"],
            ["user_credentials.credential_id"],
            name=op.f("fk_credential_usage_reads_credential_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "credential_id", name=op.f("pk_credential_usage_reads")
        ),
    )


def downgrade() -> None:
    """Drop the reads and the link; refused while an admin key is stored, since
    PostgreSQL cannot drop an enum value and the row would lose its meaning."""
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM user_credentials WHERE kind::text = 'admin_key'
          ) THEN
            RAISE EXCEPTION 'cannot downgrade: admin key credentials exist';
          END IF;
        END $$
        """
    )
    op.drop_table("credential_usage_reads")
    op.drop_index(
        op.f("ix_user_credentials_admin_credential_id"), table_name="user_credentials"
    )
    op.drop_constraint(
        op.f("fk_user_credentials_admin_credential_id"),
        "user_credentials",
        type_="foreignkey",
    )
    op.drop_column("user_credentials", "admin_credential_id")
