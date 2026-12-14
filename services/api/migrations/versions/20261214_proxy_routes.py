"""Store CLI model capabilities alongside the saved IDs."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "a17ce025b84d"
down_revision = "200c049c7344"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Keep the existing ID list readable during a rolling deploy."""
    op.add_column(
        "user_credentials",
        sa.Column("proxy_capabilities", postgresql.JSONB(), nullable=True),
    )


def downgrade() -> None:
    """Restore ID-only listings."""
    op.drop_column("user_credentials", "proxy_capabilities")
