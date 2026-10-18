"""Login gateway entries remember their cache markers; trials keep cache writes."""

import sqlalchemy as sa
from alembic import op

revision = "e3a9c51f7b20"
down_revision = "d58b9e4c2a71"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Existing login entries read as unmarked, so their next run adds markers."""
    op.add_column(
        "gateway_login_models",
        sa.Column(
            "cache_markers", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )


def downgrade() -> None:
    """Drop the column; entries keep whatever the gateway already holds."""
    op.drop_column("gateway_login_models", "cache_markers")
