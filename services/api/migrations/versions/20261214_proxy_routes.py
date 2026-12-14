"""Store CLI model capabilities and sync proxy changes through the saved-key queue."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "a17ce025b84d"
down_revision = "b76e0c43ea59"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Keep the existing ID list readable during a rolling deploy."""
    op.add_column(
        "user_credentials",
        sa.Column("proxy_capabilities", postgresql.JSONB()),
    )
    fields = (
        "secret_ref",
        "fingerprint",
        "label",
        "revoked_at",
        "proxy_listed_at",
        "proxy_url",
        "tailnet_id",
    )
    old = ", ".join(f"OLD.{field}" for field in fields)
    new = ", ".join(f"NEW.{field}" for field in fields)
    # bounded: create one trigger without scanning or rewriting existing rows.
    op.execute(f"""
        CREATE TRIGGER gateway_sync_proxy_key AFTER UPDATE OF {", ".join(fields)}
        ON user_credentials FOR EACH ROW
        WHEN (NEW.kind = 'api_proxy' AND ({old}) IS DISTINCT FROM ({new}))
        EXECUTE FUNCTION gateway_sync_saved_key()
    """)


def downgrade() -> None:
    """Restore ID-only listings and API-key-only sync."""
    op.execute("DROP TRIGGER gateway_sync_proxy_key ON user_credentials")
    op.drop_column("user_credentials", "proxy_capabilities")
