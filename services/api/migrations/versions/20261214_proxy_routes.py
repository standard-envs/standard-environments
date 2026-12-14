"""Store CLI model capabilities alongside the saved IDs."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "a17ce025b84d"
down_revision = "0c95837bf213"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Keep the existing ID list readable during a rolling deploy."""
    op.add_column(
        "user_credentials",
        sa.Column("proxy_capabilities", postgresql.JSONB()),
    )

    # bounded: only plugin preferences referencing existing proxy credentials.
    for table in ("plugin_settings", "plugin_role_settings", "user_plugin_picks"):
        op.execute(
            f"""UPDATE {table} SET via_gateway = false
                WHERE via_gateway AND credential_id IN
                (SELECT credential_id FROM user_credentials WHERE kind = 'api_proxy')"""
        )


def downgrade() -> None:
    """Restore ID-only listings."""
    op.drop_column("user_credentials", "proxy_capabilities")
