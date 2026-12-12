"""Link CLI proxies to a reusable tailnet owned by the same user."""

import sqlalchemy as sa
from alembic import op

revision = "852b1b2c3d4e"
down_revision = "852a1b2c3d4e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Give every saved tailnet a vault reference and owner-bound links."""
    op.create_table("user_tailnets",
        sa.Column("tailnet_id",sa.Uuid(),primary_key=True),
        sa.Column("user_id",sa.Text(),sa.ForeignKey("users.user_id",ondelete="CASCADE"),nullable=False),
        sa.Column("label",sa.Text(),nullable=False),
        sa.Column("secret_ref",sa.Text(),nullable=False,unique=True),
        sa.Column("revoked_at",sa.DateTime(timezone=True)),
        sa.UniqueConstraint("user_id","tailnet_id"),
    )
    op.add_column("user_credentials",sa.Column("tailnet_id",sa.Uuid()))
    op.create_foreign_key("fk_user_credentials_user_id_tailnet_id","user_credentials","user_tailnets",["user_id","tailnet_id"],["user_id","tailnet_id"])


def downgrade() -> None:
    """Remove links before removing the key registry."""
    # bounded: read-only EXISTS probes stop at the first incompatible row.
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM user_tailnets) THEN
                RAISE EXCEPTION 'cannot downgrade while saved tailnets exist';
            END IF;
        END $$
    """)
    op.drop_constraint("fk_user_credentials_user_id_tailnet_id","user_credentials",type_="foreignkey")
    op.drop_column("user_credentials","tailnet_id")
    op.drop_table("user_tailnets")
