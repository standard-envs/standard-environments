"""Mark a listed model whose server stated a build the vocabulary rejects, and keep a
digest of that text so a declaration made over it survives its repeat.
Revision ID: a7e2c5d9b814. Revises: d4a7c1e9b3f6."""

import sqlalchemy as sa
from alembic import op

revision = "a7e2c5d9b814"
down_revision = "d4a7c1e9b3f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the marker, false for every stored model, and the empty digest."""
    # Review (PR 2994), shown invalid: old rows can't tell a rejected report from a
    # silent one (the rejected text was never stored), so marking every declared
    # NULL-quantization row would refuse valid silent-server declarations; a refresh
    # records the real digest.
    op.add_column(
        "endpoint_models",
        sa.Column(
            "quantization_unrecognized",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        "endpoint_models", sa.Column("rejected_quantization_digest", sa.Text())
    )


def downgrade() -> None:
    """Drop the marker and the digest, returning to the code that predates them."""
    op.drop_column("endpoint_models", "rejected_quantization_digest")
    op.drop_column("endpoint_models", "quantization_unrecognized")
