"""Store community campaigns: a locked setup on a public benchmark, its claimed tasks
and the run groups that joined it."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "c7a3e9d15f28"
down_revision = "a93e6b1f2c07"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the two tables, then point run groups at them."""
    op.create_table(
        "campaigns",
        sa.Column(
            "campaign_id",
            sa.Uuid(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("dataset_id", sa.Uuid(), nullable=False),
        sa.Column("started_by", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("setup", JSONB(), nullable=False),
        sa.Column("harness", sa.Text(), nullable=False),
        sa.Column("harness_version", sa.Text(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("reasoning_effort", sa.Text(), nullable=True),
        sa.Column("task_total", sa.Integer(), nullable=False),
        sa.Column("finished_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("running_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("claimed_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "contributor_count", sa.Integer(), server_default="0", nullable=False
        ),
        sa.Column("score_so_far", sa.Float(), nullable=True),
        sa.Column("config_digest", sa.Text(), nullable=True),
        sa.Column("publish_error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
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
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("campaign_id"),
        sa.ForeignKeyConstraint(
            ["dataset_id"],
            ["canonical_dataset_publications.dataset_id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["started_by"], ["users.user_id"], ondelete="RESTRICT"),
        sa.CheckConstraint(
            "status IN ('starting', 'open', 'complete', 'ended')", name="status"
        ),
        sa.CheckConstraint("task_total > 0", name="task_total_positive"),
        sa.CheckConstraint(
            "config_digest IS NULL OR config_digest ~ '^sha256:[a-f0-9]{64}$'",
            name="config_digest_format",
        ),
    )
    op.create_index("ix_campaigns_dataset_id", "campaigns", ["dataset_id"])
    op.create_index(
        "uq_campaigns_open_setup",
        "campaigns",
        ["dataset_id", "harness", "harness_version", "provider", "model"],
        unique=True,
        postgresql_where=sa.text("status IN ('starting', 'open')"),
    )
    op.create_table(
        "campaign_tasks",
        sa.Column("campaign_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("task_name", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("contributor_user_id", sa.Text(), nullable=True),
        sa.Column("contributor_ref", sa.Text(), nullable=True),
        sa.Column("contributor_label", sa.Text(), nullable=True),
        sa.Column("group_id", sa.Uuid(), nullable=True),
        sa.Column("join_key", sa.Text(), nullable=True),
        sa.Column("job_id", sa.Uuid(), nullable=True),
        sa.Column("trial_id", sa.Uuid(), nullable=True),
        sa.Column("reward", sa.Float(), nullable=True),
        sa.Column("return_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_failure", sa.Text(), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("campaign_id", "task_id"),
        sa.ForeignKeyConstraint(
            ["campaign_id"], ["campaigns.campaign_id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["contributor_user_id"], ["users.user_id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["group_id"], ["run_groups.group_id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["job_id"], ["job_submissions.job_id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(["trial_id"], ["trials.trial_id"], ondelete="SET NULL"),
        sa.UniqueConstraint("campaign_id", "ordinal"),
        sa.CheckConstraint(
            "state IN ('claimed', 'running', 'finished', 'open')", name="state"
        ),
        sa.CheckConstraint(
            "(state = 'open') = (contributor_user_id IS NULL)",
            name="open_has_no_contributor",
        ),
        sa.CheckConstraint(
            "state <> 'finished' OR reward IS NOT NULL", name="finished_has_reward"
        ),
        sa.CheckConstraint("ordinal >= 0", name="ordinal_nonnegative"),
        sa.CheckConstraint("return_count >= 0", name="return_count_nonnegative"),
    )
    op.create_index("ix_campaign_tasks_group_id", "campaign_tasks", ["group_id"])
    op.create_index("ix_campaign_tasks_job_id", "campaign_tasks", ["job_id"])
    op.create_index("ix_campaign_tasks_trial_id", "campaign_tasks", ["trial_id"])
    op.create_index(
        "ix_campaign_tasks_campaign_join", "campaign_tasks", ["campaign_id", "join_key"]
    )
    op.create_index(
        "ix_campaign_tasks_unbound",
        "campaign_tasks",
        ["claimed_at"],
        postgresql_where=sa.text("group_id IS NULL AND state <> 'open'"),
    )
    op.add_column("run_groups", sa.Column("campaign_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_run_groups_campaign_id_campaigns",
        "run_groups",
        "campaigns",
        ["campaign_id"],
        ["campaign_id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_run_groups_campaign_id",
        "run_groups",
        ["campaign_id"],
        postgresql_where=sa.text("campaign_id IS NOT NULL"),
    )
    op.add_column("leaderboard_groups", sa.Column("system_key", sa.Text()))
    op.create_index(
        "uq_leaderboard_groups_system_key",
        "leaderboard_groups",
        ["dataset_id", "system_key"],
        unique=True,
        postgresql_where=sa.text("system_key IS NOT NULL"),
    )


def downgrade() -> None:
    """Drop the campaign tables; the run groups stay as ordinary runs."""
    op.drop_index("uq_leaderboard_groups_system_key", table_name="leaderboard_groups")
    op.drop_column("leaderboard_groups", "system_key")
    op.drop_index("ix_run_groups_campaign_id", table_name="run_groups")
    op.drop_constraint(
        "fk_run_groups_campaign_id_campaigns", "run_groups", type_="foreignkey"
    )
    op.drop_column("run_groups", "campaign_id")
    op.drop_table("campaign_tasks")
    op.drop_table("campaigns")
