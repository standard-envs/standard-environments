"""Mark a listed model whose copied settings passed the byte budget, so a launch is
refused. Revision ID: d4a7c1e9b3f6. Revises: e3b7c9a1d4f2."""

import sqlalchemy as sa
from alembic import op

revision = "d4a7c1e9b3f6"
down_revision = "e3b7c9a1d4f2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the marker, false for every stored model."""
    op.add_column(
        "endpoint_models",
        sa.Column(
            "copied_over_budget",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    """Drop the marker; a launch is refused again once a probe finds it over."""
    op.drop_column("endpoint_models", "copied_over_budget")
