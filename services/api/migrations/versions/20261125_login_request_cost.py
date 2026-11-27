"""Store the request fee last sent on a login's gateway entry."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b4e8a1c72d09"
down_revision: str | Sequence[str] | None = "c3e8a1b74f26"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the fee beside the entry's token rates. Existing entries have none."""
    op.add_column(
        "gateway_login_models",
        sa.Column("request_cost", sa.Float(), nullable=True),
    )
    op.add_column(
        "plugin_run_gateway_routes",
        sa.Column("request_cost", sa.Float(), nullable=True),
    )
    op.add_column(
        "plugin_run_gateway_routes",
        sa.Column(
            "request_cost_known",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    """Drop the fee. A login entry then registers token rates only."""
    op.drop_column("plugin_run_gateway_routes", "request_cost_known")
    op.drop_column("plugin_run_gateway_routes", "request_cost")
    op.drop_column("gateway_login_models", "request_cost")
