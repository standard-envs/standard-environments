"""Store each leaderboard group's Analyze board and each benchmark's judge pairing,
promote `[metadata] case`, and queue every scored family so the next projection fills
both."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

revision = "dc42a723095b"
down_revision = "b9d4f27a6c31"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the Analyze stats tables, add `tasks.case_key`, queue scored families."""
    # `[metadata] case` exists only in bundles on GCS, so this cannot fill `case_key`.
    # `ge-ingest task-runtime-backfill --force` fills it after deploy, as for other
    # indexed facts. The tasks queue trigger then refreshes each board as it commits.
    op.add_column("tasks", sa.Column("case_key", sa.Text(), nullable=True))
    op.create_index("ix_tasks_case_key", "tasks", ["case_key"])
    op.create_table(
        "analyze_group_stats",
        sa.Column("benchmark_id", sa.Uuid(), nullable=False),
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("partition_id", sa.Text(), nullable=False),
        sa.Column("revision", sa.Text(), nullable=True),
        sa.Column("trial_ids", ARRAY(sa.Uuid()), nullable=False),
        sa.Column("run_group_ids", ARRAY(sa.Uuid()), nullable=False),
        sa.Column("document", JSONB(), nullable=False),
        sa.Column(
            "computed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["benchmark_id"],
            ["custom_benchmarks.benchmark_id"],
            name=op.f("fk_analyze_group_stats_benchmark_id_custom_benchmarks"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "benchmark_id",
            "group_id",
            "partition_id",
            name=op.f("pk_analyze_group_stats"),
        ),
    )
    op.create_table(
        "analyze_judge_stats",
        sa.Column("benchmark_id", sa.Uuid(), nullable=False),
        sa.Column("trial_ids", ARRAY(sa.Uuid()), nullable=False),
        sa.Column("run_group_ids", ARRAY(sa.Uuid()), nullable=False),
        sa.Column("document", JSONB(), nullable=False),
        sa.Column(
            "computed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["benchmark_id"],
            ["custom_benchmarks.benchmark_id"],
            name=op.f("fk_analyze_judge_stats_benchmark_id_custom_benchmarks"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("benchmark_id", name=op.f("pk_analyze_judge_stats")),
    )
    # The control worker's start-up pass projects these, which re-stores every trial's
    # metrics (two new registry rows) and calculates every group's board.
    op.execute(
        "INSERT INTO score_refresh_queue(task_org, task_name) "
        "SELECT DISTINCT task_org, task_name FROM trial_outcomes"
    )


def downgrade() -> None:
    """Drop the Analyze stats tables and `tasks.case_key`."""
    op.drop_table("analyze_judge_stats")
    op.drop_table("analyze_group_stats")
    op.drop_index("ix_tasks_case_key", table_name="tasks")
    op.drop_column("tasks", "case_key")
