"""Store a custom benchmark's rounds at the end of its rebuild.
Revision ID: 6519f00fbe02."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

revision = "6519f00fbe02"
down_revision = "9b4d2f7a1c36"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the stored-rounds header and its rows; a missing header is served live."""
    op.create_table(
        "stored_benchmark_rounds",
        sa.Column("benchmark_id", sa.Uuid(), nullable=False),
        sa.Column(
            "computed_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("unattributed_failures", JSONB(), nullable=False),
        sa.Column("trial_ids", ARRAY(sa.Uuid()), nullable=False),
        sa.Column("run_group_ids", ARRAY(sa.Uuid()), nullable=False),
        sa.Column("named_run_group_ids", ARRAY(sa.Uuid()), nullable=False),
        sa.Column("task_ids", ARRAY(sa.Uuid()), nullable=False),
        sa.Column("page_trial_ids", ARRAY(sa.Uuid()), nullable=False),
        sa.ForeignKeyConstraint(
            ["benchmark_id"],
            ["custom_benchmarks.benchmark_id"],
            name=op.f("fk_stored_benchmark_rounds_benchmark_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "benchmark_id", name=op.f("pk_stored_benchmark_rounds")
        ),
    )
    op.create_table(
        "stored_benchmark_round_rows",
        sa.Column("benchmark_id", sa.Uuid(), nullable=False),
        sa.Column("config_digest", sa.Text(), nullable=False),
        sa.Column("round_pool", sa.Text(), nullable=False),
        sa.Column("round_number", sa.Integer(), nullable=False),
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("complete", sa.Boolean(), nullable=False),
        sa.Column("score", sa.Float(), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.ForeignKeyConstraint(
            ["benchmark_id"],
            ["stored_benchmark_rounds.benchmark_id"],
            name=op.f("fk_stored_benchmark_round_rows_benchmark_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "benchmark_id",
            "config_digest",
            "round_pool",
            "round_number",
            name=op.f("pk_stored_benchmark_round_rows"),
        ),
    )


def downgrade() -> None:
    """Drop the rows, then the header."""
    op.drop_table("stored_benchmark_round_rows")
    op.drop_table("stored_benchmark_rounds")
