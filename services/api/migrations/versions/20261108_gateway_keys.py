"""Gateway keys: a key made in Settings and the saved key the gateway holds."""

import sqlalchemy as sa
from alembic import op

revision = "e7d2b4f19a06"
down_revision = "b3e7d91f4a26"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the two tables; every row starts empty, so nothing is backfilled."""
    op.create_table(
        "gateway_key_credentials",
        sa.Column("credential_id", sa.Uuid(), nullable=False),
        sa.Column("gateway_id", sa.Text(), nullable=False),
        sa.Column("synced_fingerprint", sa.Text(), nullable=False),
        sa.Column("registered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["credential_id"],
            ["user_credentials.credential_id"],
            name=op.f("fk_gateway_key_credentials_credential_id_user_credentials"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint(
            "credential_id", name=op.f("pk_gateway_key_credentials")
        ),
    )
    op.create_table(
        "gateway_keys",
        sa.Column("key_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("credential_id", sa.Uuid(), nullable=False),
        sa.Column("gateway_id", sa.Text(), nullable=False),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column("token_id", sa.Text(), nullable=False),
        sa.Column("last_four", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["credential_id"],
            ["gateway_key_credentials.credential_id"],
            name=op.f("fk_gateway_keys_credential_id_gateway_key_credentials"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.user_id"],
            name=op.f("fk_gateway_keys_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("key_id", name=op.f("pk_gateway_keys")),
        sa.UniqueConstraint("token_id", name=op.f("uq_gateway_keys_token_id")),
    )
    op.create_index(
        op.f("ix_gateway_keys_credential_id"), "gateway_keys", ["credential_id"]
    )
    op.create_index(op.f("ix_gateway_keys_user_id"), "gateway_keys", ["user_id"])


def downgrade() -> None:
    """Drop both tables; the keys they name stay on the gateway until they expire."""
    op.drop_table("gateway_keys")
    op.drop_table("gateway_key_credentials")
