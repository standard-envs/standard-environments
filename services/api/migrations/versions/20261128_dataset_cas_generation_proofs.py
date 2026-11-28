"""Record the SHA-256 verification of a live dataset CAS generation."""

import sqlalchemy as sa
from alembic import op

revision = "76fd0b31c29e"
down_revision = "75f64c52890d"
branch_labels = None
depends_on = None

TABLE = "dataset_cas_generation_proofs"


def upgrade() -> None:
    """Create a proof store without backfilling or changing publications."""
    op.create_table(
        TABLE,
        sa.Column("namespace", sa.Text(), nullable=False),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column("generation", sa.BigInteger(), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("namespace", "digest", "generation"),
        sa.CheckConstraint(
            "digest IS NULL OR digest ~ '^sha256:[0-9a-f]{64}$'",
            name="digest_format",
        ),
        sa.CheckConstraint("generation > 0", name="generation_positive"),
        sa.CheckConstraint("size_bytes >= 0", name="size_nonnegative"),
    )


def downgrade() -> None:
    """Discard the cached proofs. Objects and publications stay intact."""
    op.drop_table(TABLE)
