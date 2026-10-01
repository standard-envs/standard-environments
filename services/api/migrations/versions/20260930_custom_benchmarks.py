"""Custom benchmarks: a user's ordered, owner-only collection of their forks, and
run groups that launch over one. Revision ID: 1d9e2f3a4b5c. Revises: 30b1c2d3e4f5."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "1d9e2f3a4b5c"
down_revision: str | None = "30b1c2d3e4f5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create custom benchmarks and their members, and let run groups name one."""
    op.create_table(
        "custom_benchmarks",
        sa.Column(
            "benchmark_id",
            sa.Uuid(),
            primary_key=True,
            server_default=sa.func.gen_random_uuid(),
        ),
        sa.Column(
            "owner_id",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("visibility", sa.Text(), nullable=False, server_default="private"),
        sa.Column("domain_keys", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("capability_keys", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column(
            "environment_keys",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default="{}",
        ),
        sa.Column("taxonomy_version", sa.Text(), nullable=False),
        sa.Column(
            "tags", postgresql.ARRAY(sa.Text()), nullable=False, server_default="{}"
        ),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("length(btrim(name)) > 0", name="name_nonblank"),
        sa.CheckConstraint(
            "visibility IN ('private', 'public')", name="visibility_closed"
        ),
    )
    op.create_index("ix_custom_benchmarks_owner_id", "custom_benchmarks", ["owner_id"])
    op.create_index(
        "uq_custom_benchmarks_owner_name_live",
        "custom_benchmarks",
        ["owner_id", "name"],
        unique=True,
        postgresql_where=sa.text("archived_at IS NULL"),
    )
    op.create_table(
        "custom_benchmark_tasks",
        sa.Column(
            "benchmark_id",
            sa.Uuid(),
            sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("task_digest", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint(
            "benchmark_id",
            "ordinal",
            name=op.f("pk_custom_benchmark_tasks"),
            deferrable=True,
            initially="IMMEDIATE",
        ),
        sa.ForeignKeyConstraint(
            ("task_id", "task_digest"),
            ("tasks.task_id", "tasks.digest"),
            name="fk_custom_benchmark_task_exact",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("benchmark_id", "task_id"),
        sa.CheckConstraint("ordinal >= 0", name="ordinal_nonnegative"),
        sa.CheckConstraint(
            "task_digest IS NULL OR task_digest ~ '^sha256:[a-f0-9]{64}$'",
            name="task_digest_format",
        ),
    )
    op.create_index(
        "ix_custom_benchmark_tasks_task_id", "custom_benchmark_tasks", ["task_id"]
    )

    op.alter_column("run_groups", "dataset_id", nullable=True)
    op.add_column(
        "run_groups",
        sa.Column(
            "custom_benchmark_id",
            sa.Uuid(),
            sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="RESTRICT"),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_run_groups_custom_benchmark_id", "run_groups", ["custom_benchmark_id"]
    )
    name = op.f("ck_run_groups_one_task_source")
    op.create_check_constraint(
        name,
        "run_groups",
        "(dataset_id IS NULL) <> (custom_benchmark_id IS NULL)",
        postgresql_not_valid=True,
    )
    # The NOT VALID add's exclusive lock ends at this commit,
    # so the validating scan then blocks no writes.
    with op.get_context().autocommit_block():
        op.execute(f"ALTER TABLE run_groups VALIDATE CONSTRAINT {name}")


def downgrade() -> None:
    """Drop the custom benchmark source from run groups, then both tables.
    Refused while any benchmark or run over one exists: dropping them loses user data."""
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM run_groups WHERE custom_benchmark_id IS NOT NULL)
          THEN
            RAISE EXCEPTION 'cannot downgrade: run groups over custom benchmarks exist';
          END IF;
          IF EXISTS (SELECT 1 FROM custom_benchmarks) THEN
            RAISE EXCEPTION 'cannot downgrade: custom benchmarks exist';
          END IF;
        END $$
        """
    )
    op.drop_constraint(
        op.f("ck_run_groups_one_task_source"), "run_groups", type_="check"
    )
    op.drop_index("ix_run_groups_custom_benchmark_id", table_name="run_groups")
    op.drop_column("run_groups", "custom_benchmark_id")
    op.alter_column("run_groups", "dataset_id", nullable=False)
    op.drop_index(
        "ix_custom_benchmark_tasks_task_id", table_name="custom_benchmark_tasks"
    )
    op.drop_table("custom_benchmark_tasks")
    op.drop_index(
        "uq_custom_benchmarks_owner_name_live", table_name="custom_benchmarks"
    )
    op.drop_index("ix_custom_benchmarks_owner_id", table_name="custom_benchmarks")
    op.drop_table("custom_benchmarks")
