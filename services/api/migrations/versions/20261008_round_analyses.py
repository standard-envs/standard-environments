"""Store published analyses of completed benchmark rounds."""

import sqlalchemy as sa
from alembic import op

revision = "d7a3f19c2e40"
down_revision = "c4e1d8a2f6b9"
branch_labels = None
depends_on = None

_DIGEST = "^sha256:[a-f0-9]{64}$"


def upgrade() -> None:
    """Create `round_analyses`: one row per published report, its files in CAS."""
    op.create_table(
        "round_analyses",
        sa.Column("analysis_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "round_id",
            sa.Uuid(),
            sa.ForeignKey("completed_rounds.round_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("round_revision", sa.Integer(), nullable=False),
        sa.Column("membership_digest", sa.Text(), nullable=False),
        sa.Column("manifest_digest", sa.Text(), nullable=False),
        sa.Column("file_count", sa.Integer(), nullable=False),
        sa.Column("unpacked_bytes", sa.BigInteger(), nullable=False),
        sa.Column("producer", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column(
            "submitted_by",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("round_revision > 0", name="round_revision_positive"),
        sa.CheckConstraint("file_count > 0", name="file_count_positive"),
        sa.CheckConstraint("unpacked_bytes >= 0", name="unpacked_bytes_nonnegative"),
        sa.CheckConstraint(
            "char_length(producer) BETWEEN 1 AND 200", name="producer_length"
        ),
        sa.CheckConstraint(
            "model IS NULL OR char_length(model) BETWEEN 1 AND 200",
            name="model_length",
        ),
        sa.CheckConstraint(
            f"membership_digest IS NULL OR membership_digest ~ '{_DIGEST}'",
            name="membership_digest_format",
        ),
        sa.CheckConstraint(
            f"manifest_digest IS NULL OR manifest_digest ~ '{_DIGEST}'",
            name="manifest_digest_format",
        ),
    )
    op.create_index(
        "ix_round_analyses_round_created", "round_analyses", ["round_id", "created_at"]
    )
    op.create_index(
        "ix_round_analyses_submitted_by", "round_analyses", ["submitted_by"]
    )


def downgrade() -> None:
    """Drop `round_analyses`; the CAS objects stay for the sweep to judge."""
    op.drop_table("round_analyses")
