"""Record each stored digest's credential verdict, so its bytes are checked once."""

import sqlalchemy as sa
from alembic import op

revision = "b3f0d82c4e19"
down_revision = "7c1d4e9a52b3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add one verdict row per digest and scanner rules."""
    op.create_table(
        "content_scans",
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column("rules", sa.Text(), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("flagged", sa.Boolean(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("digest ~ '^sha256:[a-f0-9]{64}$'", name="digest_shape"),
        sa.CheckConstraint("rules ~ '^[a-f0-9]{64}$'", name="rules_shape"),
        sa.CheckConstraint("size_bytes >= 0", name="size_nonnegative"),
        sa.PrimaryKeyConstraint("digest", "rules"),
    )


def downgrade() -> None:
    """Drop the verdicts; every stored file is scanned again when next read."""
    op.drop_table("content_scans")
