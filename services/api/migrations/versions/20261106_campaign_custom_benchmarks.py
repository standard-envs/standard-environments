"""Let a campaign run on a published custom benchmark: exactly one task source per
campaign, and one live campaign per setup on each kind of source."""

import sqlalchemy as sa
from alembic import op

revision = "4143d196bb03"
down_revision = "9c4e7b2a6d18"
branch_labels = None
depends_on = None

_LIVE = sa.text("status IN ('starting', 'filling', 'open')")
_SETUP = ["harness", "harness_version", "provider", "model"]


def upgrade() -> None:
    """Add the custom source beside the dataset one, with its own live-setup index."""
    op.alter_column("campaigns", "dataset_id", nullable=True)
    op.add_column(
        "campaigns", sa.Column("custom_benchmark_id", sa.Uuid(), nullable=True)
    )
    op.create_foreign_key(
        op.f("fk_campaigns_custom_benchmark_id"),
        "campaigns",
        "custom_benchmarks",
        ["custom_benchmark_id"],
        ["benchmark_id"],
        ondelete="CASCADE",
    )
    op.create_index(
        "ix_campaigns_custom_benchmark_id", "campaigns", ["custom_benchmark_id"]
    )
    op.create_check_constraint(
        op.f("ck_campaigns_one_task_source"),
        "campaigns",
        "(dataset_id IS NULL) <> (custom_benchmark_id IS NULL)",
    )
    # NULLs never conflict in a unique index, so the dataset index cannot enforce these.
    op.create_index(
        "uq_campaigns_open_custom_setup",
        "campaigns",
        ["custom_benchmark_id", *_SETUP],
        unique=True,
        postgresql_where=_LIVE,
    )


def downgrade() -> None:
    """Delete custom campaigns, which earlier code cannot read, then undo the rest."""
    op.execute("DELETE FROM campaigns WHERE custom_benchmark_id IS NOT NULL")
    op.drop_index("uq_campaigns_open_custom_setup", table_name="campaigns")
    op.drop_constraint(op.f("ck_campaigns_one_task_source"), "campaigns", type_="check")
    op.drop_index("ix_campaigns_custom_benchmark_id", table_name="campaigns")
    op.drop_constraint(
        op.f("fk_campaigns_custom_benchmark_id"),
        "campaigns",
        type_="foreignkey",
    )
    op.drop_column("campaigns", "custom_benchmark_id")
    op.alter_column("campaigns", "dataset_id", nullable=False)
