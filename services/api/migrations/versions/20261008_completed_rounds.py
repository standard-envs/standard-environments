"""Store an id for each complete community benchmark round."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "c4e1d8a2f6b9"
down_revision = "f8b52da03c69"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create `completed_rounds`, keyed by round position, with its member trials."""
    op.create_table(
        "completed_rounds",
        sa.Column("round_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "dataset_id",
            sa.Uuid(),
            sa.ForeignKey(
                "canonical_dataset_publications.dataset_id", ondelete="CASCADE"
            ),
            nullable=False,
        ),
        sa.Column("config_digest", sa.Text(), nullable=False),
        sa.Column("round_pool", sa.Text(), nullable=False),
        sa.Column("round_number", sa.Integer(), nullable=False),
        sa.Column("member_trial_ids", ARRAY(sa.Uuid()), nullable=False),
        sa.Column("membership_digest", sa.Text(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("incomplete_since", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "registered_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "dataset_id",
            "config_digest",
            "round_pool",
            "round_number",
            name="uq_completed_round_position",
        ),
        sa.CheckConstraint("round_number >= 1", name="round_number_positive"),
        sa.CheckConstraint("revision >= 1", name="revision_positive"),
        sa.CheckConstraint(
            "cardinality(member_trial_ids) > 0", name="members_nonempty"
        ),
        sa.CheckConstraint(
            "membership_digest IS NULL OR membership_digest ~ '^sha256:[a-f0-9]{64}$'",
            name="membership_digest_format",
        ),
    )


def downgrade() -> None:
    """Drop the stored round ids; the leaderboard still computes every round."""
    op.drop_table("completed_rounds")
