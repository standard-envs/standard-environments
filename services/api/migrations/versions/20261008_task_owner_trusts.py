"""Record an author's trust in one private task version for on-demand image builds."""

import sqlalchemy as sa
from alembic import op

revision = "7d3a9e51c2b8"
down_revision = "c4e1d8a2f6b9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create `task_owner_trusts`, one exact-digest receipt per task version."""
    op.create_table(
        "task_owner_trusts",
        sa.Column("task_id", sa.Uuid(), primary_key=True),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column(
            "trusted_by",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("nop_reward", sa.Float(), nullable=False),
        sa.Column("oracle_reward", sa.Float(), nullable=False),
        sa.Column("gate_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "trusted_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ("task_id", "digest"),
            ("tasks.task_id", "tasks.digest"),
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "digest IS NULL OR digest ~ '^sha256:[0-9a-f]{64}$'", name="digest_format"
        ),
    )


def downgrade() -> None:
    """Drop `task_owner_trusts`."""
    op.drop_table("task_owner_trusts")
