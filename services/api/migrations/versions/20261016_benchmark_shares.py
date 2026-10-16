"""Named view and edit grants for custom benchmarks."""

import sqlalchemy as sa
from alembic import op

revision = "b7e1a6c93f20"
down_revision = "f15c0a8b9e21"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Store explicit grants independently of task publication visibility."""
    op.create_table(
        "custom_benchmark_shares",
        sa.Column(
            "benchmark_id",
            sa.Uuid(),
            sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "user_id",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("can_edit", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column(
            "granted_by", sa.Text(), sa.ForeignKey("users.user_id"), nullable=False
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_custom_benchmark_shares_user_id", "custom_benchmark_shares", ["user_id"]
    )


def downgrade() -> None:
    """Remove only benchmark sharing grants."""
    has_shares = sa.text("SELECT EXISTS (SELECT 1 FROM custom_benchmark_shares)")
    if op.get_bind().scalar(has_shares):
        raise RuntimeError("revoke benchmark shares before downgrading")
    op.drop_table("custom_benchmark_shares")
