"""Retain deduplicated full private benchmark membership on partial launches."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "f6b8a02d913c"
down_revision = "d6a3f2189b07"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Store immutable membership once per benchmark and reference it from groups."""
    op.create_table(
        "benchmark_membership_snapshots",
        sa.Column(
            "benchmark_id",
            sa.Uuid(),
            sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("digest", sa.Text(), primary_key=True),
        sa.Column("members", JSONB(), nullable=False),
        sa.Column(
            "size_bytes", sa.Integer(),
            sa.Computed("octet_length(members::text)", persisted=True),
            nullable=False,
        ),
        sa.CheckConstraint(
            "digest IS NULL OR digest ~ '^sha256:[0-9a-f]{64}$'", name="digest_format"
        ),
    )
    op.add_column(
        "run_groups", sa.Column("benchmark_snapshot_digest", sa.Text(), nullable=True)
    )
    # ADD COLUMN already holds ACCESS EXCLUSIVE until this transaction commits.
    # NOT VALID then VALIDATE here cannot release it; retain the atomic schema change.
    op.create_foreign_key(
        "fk_run_groups_benchmark_snapshot",
        "run_groups",
        "benchmark_membership_snapshots",
        ["custom_benchmark_id", "benchmark_snapshot_digest"],
        ["benchmark_id", "digest"],
        ondelete="RESTRICT",
    )


def downgrade() -> None:
    """Remove group references before the immutable membership documents."""
    op.drop_constraint(
        "fk_run_groups_benchmark_snapshot", "run_groups", type_="foreignkey"
    )
    op.drop_column("run_groups", "benchmark_snapshot_digest")
    op.drop_table("benchmark_membership_snapshots")
