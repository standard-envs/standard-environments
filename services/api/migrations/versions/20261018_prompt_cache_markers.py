"""Login gateway entries remember their cache markers; cost rows keep cache writes."""

import sqlalchemy as sa
from alembic import op

revision = "e3a9c51f7b20"
down_revision = "e7a3c91f5b20"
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
    op.add_column(
        "cost_attribution", sa.Column("n_cache_write_tokens", sa.BigInteger())
    )


def downgrade() -> None:
    """Drop both columns; gateway entries keep whatever they already hold."""
    op.drop_column("cost_attribution", "n_cache_write_tokens")
    op.drop_column("gateway_login_models", "cache_markers")
