"""Mark a listed model whose server stated a build the vocabulary rejects, so the
owner's declaration is no cover. Revision ID: a7e2c5d9b814. Revises: d4a7c1e9b3f6."""

import sqlalchemy as sa
from alembic import op

revision = "a7e2c5d9b814"
down_revision = "d4a7c1e9b3f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the marker, false for every stored model."""
    op.add_column(
        "endpoint_models",
        sa.Column(
            "quantization_unrecognized",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    """Drop the marker, returning to the code that predates it."""
    op.drop_column("endpoint_models", "quantization_unrecognized")
