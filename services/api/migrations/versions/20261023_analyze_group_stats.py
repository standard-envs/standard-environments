"""Store each leaderboard group's Analyze board and each benchmark's judge pairing,
promote `[metadata] case`, and queue every scored family so the next projection fills
both."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

revision = "dc42a723095b"
down_revision = "b6d2f81a3c47"
branch_labels = None
depends_on = None

#: The tasks family query of `20261022_in_transaction_scores`, unchanged.
TASK_FAMILIES = "SELECT c.org, c.name, NULL::uuid FROM changed c"


def _tasks_update_trigger(columns: str) -> None:
    """Re-create the score queue's update trigger on tasks, watching these columns."""
    op.execute("DROP TRIGGER IF EXISTS score_refresh_update ON tasks")
    op.execute(
        "CREATE TRIGGER score_refresh_update AFTER UPDATE ON tasks"
        " REFERENCING OLD TABLE AS old_score_rows NEW TABLE AS new_score_rows"
        " FOR EACH STATEMENT EXECUTE FUNCTION queue_score_refresh("
        f"'{TASK_FAMILIES}', '{columns}')"
    )


def upgrade() -> None:
    """Create the Analyze stats tables, add `tasks.case_key`, queue scored families."""
    # `[metadata] case` exists only in bundles on GCS, so this cannot fill `case_key`.
    # `ge-ingest task-runtime-backfill --force` fills it after deploy, as for other
    # indexed facts. The tasks queue trigger then refreshes each board as it commits.
    # Unindexed: a case is read with its task, and a B-tree entry would cap its length.
    op.add_column("tasks", sa.Column("case_key", sa.Text(), nullable=True))
    _tasks_update_trigger("task_id, org, name, version, case_key")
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
    # The start-up pass projects these: every trial's metrics and every group's board; a
    # family the outgoing release writes first is requeued after Deploy (worker-loop).
    # Review finding (PR 1174, unscored benchmarks get no board here) stands: a group
    # with no scored trial has nothing to compare, and its tab shows the API's "no
    # statistics stored yet" until its first score or member edit stores a board.
    op.execute(
        "INSERT INTO score_refresh_queue(task_org, task_name) "
        "SELECT DISTINCT task_org, task_name FROM trial_outcomes"
    )


def downgrade() -> None:
    """Drop the Analyze stats tables and `tasks.case_key`."""
    op.drop_table("analyze_judge_stats")
    op.drop_table("analyze_group_stats")
    _tasks_update_trigger("task_id, org, name, version")
    op.drop_column("tasks", "case_key")
