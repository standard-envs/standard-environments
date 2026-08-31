"""Persist immutable run groups and their child-job membership."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "154c1b2c3d4e"
down_revision: str | Sequence[str] | None = "141a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_EXACT_SELECTOR_CHECK = (
    "(name = 'AGY_MODEL_EFFORT' AND value IN ('high', 'low', 'medium')) OR "
    "(name = 'CODEX_MODEL_EFFORT' AND value IN "
    "('high', 'low', 'max', 'medium', 'ultra', 'xhigh')) OR "
    "(name = 'REWARDKIT_JUDGE' AND value IN "
    "('agy', 'claude-code', 'codex')) OR "
    "(name = 'REWARDKIT_MODEL' AND value IN "
    "('claude-opus-4-6', 'claude-opus-4-6-thinking', 'claude-sonnet-4-6', "
    "'gemini-3.1-pro-high', 'gemini-3.1-pro-low', 'gemini-3.5-flash-high', "
    "'gemini-3.5-flash-low', 'gemini-3.5-flash-medium', "
    "'gemini-3.6-flash-high', 'gemini-3.6-flash-low', "
    "'gemini-3.6-flash-medium', 'gemini-3.7-flash-high', "
    "'gemini-3.7-flash-low', 'gemini-3.7-flash-medium', "
    "'gpt-oss-120b-medium', 'opus', 'sonnet')) OR "
    "(name = 'REWARDKIT_JUDGE' AND value ~ "
    "'^openrouter/[a-z0-9][a-z0-9._-]{0,48}/"
    "[a-z0-9][a-z0-9._:-]{0,48}$' AND value NOT LIKE '%sk-%') OR "
    "(name = 'REWARDKIT_MODEL' AND value ~ "
    "'^[a-z0-9][a-z0-9.-]{0,48}$' AND value NOT LIKE '%sk-%')"
)


def upgrade() -> None:
    op.create_table(
        "run_groups",
        sa.Column(
            "group_id",
            sa.Uuid(),
            server_default=sa.func.gen_random_uuid(),
            nullable=False,
        ),
        sa.Column("dataset_id", sa.Uuid(), nullable=False),
        sa.Column("dataset_manifest_digest", sa.Text(), nullable=False),
        sa.Column("submitted_by", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column("request_digest", sa.Text(), nullable=False),
        sa.Column("task_set_digest", sa.Text(), nullable=False),
        sa.Column("n_attempts", sa.Integer(), nullable=False),
        sa.Column("selected_task_count", sa.Integer(), nullable=False),
        sa.Column("target_count", sa.Integer(), nullable=False),
        sa.Column("planned_trial_count", sa.Integer(), nullable=False),
        sa.Column("gateway", sa.Text()),
        sa.Column("agent_credential_id", sa.Uuid()),
        sa.Column("judge_credential_id", sa.Uuid()),
        sa.Column("environment", sa.Text(), nullable=False),
        sa.Column("sandbox_project_id", sa.Text()),
        sa.Column("sandbox_region", sa.Text()),
        sa.Column("sandbox_machine_type", sa.Text()),
        sa.Column("sandbox_provisioning_model", sa.Text()),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "dataset_manifest_digest ~ '^sha256:[0-9a-f]{64}$'",
            name=op.f("ck_run_groups_dataset_manifest_digest_format"),
        ),
        sa.CheckConstraint(
            "task_set_digest ~ '^sha256:[0-9a-f]{64}$'",
            name=op.f("ck_run_groups_task_set_digest_format"),
        ),
        sa.CheckConstraint(
            "request_digest ~ '^sha256:[0-9a-f]{64}$'",
            name=op.f("ck_run_groups_request_digest_format"),
        ),
        sa.CheckConstraint(
            "length(btrim(idempotency_key)) > 0",
            name=op.f("ck_run_groups_key_nonempty"),
        ),
        sa.CheckConstraint(
            "n_attempts >= 1", name=op.f("ck_run_groups_attempts_positive")
        ),
        sa.CheckConstraint(
            "selected_task_count >= 1", name=op.f("ck_run_groups_tasks_positive")
        ),
        sa.CheckConstraint(
            "target_count >= 1", name=op.f("ck_run_groups_targets_positive")
        ),
        sa.CheckConstraint(
            "planned_trial_count >= 1", name=op.f("ck_run_groups_trials_positive")
        ),
        sa.CheckConstraint(
            "planned_trial_count = selected_task_count * target_count * n_attempts",
            name=op.f("ck_run_groups_planned_trials_exact"),
        ),
        sa.CheckConstraint(
            "gateway IS NULL OR gateway = 'litellm'",
            name=op.f("ck_run_groups_gateway_supported"),
        ),
        sa.ForeignKeyConstraint(
            ["dataset_id"],
            ["canonical_dataset_publications.dataset_id"],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["submitted_by"], ["users.user_id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("group_id"),
        sa.UniqueConstraint("submitted_by", "idempotency_key"),
    )
    op.create_index(op.f("ix_run_groups_dataset_id"), "run_groups", ["dataset_id"])
    op.create_table(
        "run_group_tasks",
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("task_digest", sa.Text(), nullable=False),
        sa.Column("archive_digest", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "ordinal >= 0", name=op.f("ck_run_group_tasks_ordinal_nonnegative")
        ),
        sa.CheckConstraint(
            "task_digest ~ '^sha256:[0-9a-f]{64}$'",
            name=op.f("ck_run_group_tasks_task_digest_format"),
        ),
        sa.CheckConstraint(
            "archive_digest ~ '^sha256:[0-9a-f]{64}$'",
            name=op.f("ck_run_group_tasks_archive_digest_format"),
        ),
        sa.ForeignKeyConstraint(
            ["group_id"], ["run_groups.group_id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["task_id", "task_digest"],
            ["tasks.task_id", "tasks.digest"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("group_id", "ordinal"),
        sa.UniqueConstraint("group_id", "task_id"),
    )
    op.create_table(
        "run_group_targets",
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("harness", sa.Text(), nullable=False),
        sa.Column("model_name", sa.Text()),
        sa.CheckConstraint(
            "ordinal >= 0", name=op.f("ck_run_group_targets_ordinal_nonnegative")
        ),
        sa.CheckConstraint(
            "length(btrim(harness)) > 0",
            name=op.f("ck_run_group_targets_harness_nonempty"),
        ),
        sa.ForeignKeyConstraint(
            ["group_id"], ["run_groups.group_id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("group_id", "ordinal"),
    )
    op.create_table(
        "run_group_env",
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.CheckConstraint(
            _EXACT_SELECTOR_CHECK, name=op.f("ck_run_group_env_exact_selector")
        ),
        sa.ForeignKeyConstraint(
            ["group_id"], ["run_groups.group_id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("group_id", "name"),
    )
    op.create_table(
        "run_group_jobs",
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["job_id"], ["job_submissions.job_id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["group_id", "task_id"],
            ["run_group_tasks.group_id", "run_group_tasks.task_id"],
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("group_id", "task_id"),
        sa.PrimaryKeyConstraint("job_id"),
    )


def downgrade() -> None:
    op.drop_table("run_group_jobs")
    op.drop_table("run_group_env")
    op.drop_table("run_group_targets")
    op.drop_table("run_group_tasks")
    op.drop_index(op.f("ix_run_groups_dataset_id"), table_name="run_groups")
    op.drop_table("run_groups")
