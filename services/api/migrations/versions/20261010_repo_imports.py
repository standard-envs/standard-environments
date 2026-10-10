"""Record imports of a repository's committed eval tasks, and repository benchmarks."""

import sqlalchemy as sa
from alembic import op

revision = "6a36865f45b6"
down_revision = "c6d1a8e3f027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create `repo_imports`, `repo_import_tasks` and `repo_benchmarks`."""
    op.create_table(
        "repo_imports",
        sa.Column("import_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "source_id",
            sa.Uuid(),
            sa.ForeignKey("repo_sources.source_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("commit_sha", sa.Text(), nullable=False),
        sa.Column("gate_evidence", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), server_default="running", nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "state IN ('running', 'done', 'failed')", name="state_known"
        ),
        sa.CheckConstraint("commit_sha ~ '^[0-9a-f]{40}$'", name="commit_shape"),
    )
    op.create_index(
        "one_running_import_per_source",
        "repo_imports",
        ["source_id"],
        unique=True,
        postgresql_where=sa.text("state = 'running'"),
    )
    op.create_index(
        "ix_repo_imports_source_created", "repo_imports", ["source_id", "created_at"]
    )
    op.create_table(
        "repo_import_tasks",
        sa.Column(
            "import_id",
            sa.Uuid(),
            sa.ForeignKey("repo_imports.import_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("path", sa.Text(), primary_key=True),
        sa.Column("tree_sha", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), server_default="pending", nullable=False),
        sa.Column("task_id", sa.Uuid(), sa.ForeignKey("tasks.task_id"), nullable=True),
        sa.Column("trusted", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "state IN ('pending', 'done', 'failed')", name="state_known"
        ),
        sa.CheckConstraint(
            "state <> 'done' OR task_id IS NOT NULL", name="done_has_task"
        ),
    )
    op.create_table(
        "repo_benchmarks",
        sa.Column(
            "benchmark_id",
            sa.Uuid(),
            sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "source_id",
            sa.Uuid(),
            sa.ForeignKey("repo_sources.source_id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column(
            "import_id",
            sa.Uuid(),
            sa.ForeignKey("repo_imports.import_id"),
            nullable=True,
        ),
    )


def downgrade() -> None:
    """Drop the three tables; the private versions imports made stay."""
    op.drop_table("repo_benchmarks")
    op.drop_table("repo_import_tasks")
    op.drop_index("ix_repo_imports_source_created", table_name="repo_imports")
    op.drop_index("one_running_import_per_source", table_name="repo_imports")
    op.drop_table("repo_imports")
