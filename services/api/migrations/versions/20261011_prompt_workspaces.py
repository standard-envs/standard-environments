"""Store prompt workspaces: edits to a repository benchmark's skills and templates, and
the task drafts that hold its edited instructions."""

import sqlalchemy as sa
from alembic import op

revision = "c7a2e9d41b6f"
down_revision = "8d2f4b6a1c93"
branch_labels = None
depends_on = None

_DIGEST = "^sha256:[a-f0-9]{64}$"


def upgrade() -> None:
    """Create `prompt_workspaces`, `prompt_workspace_files` and
    `prompt_workspace_drafts`."""
    op.create_table(
        "prompt_workspaces",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "benchmark_id",
            sa.Uuid(),
            sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column(
            "import_id",
            sa.Uuid(),
            sa.ForeignKey("repo_imports.import_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "committed_overlay_id",
            sa.Uuid(),
            sa.ForeignKey("skill_overlays.overlay_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("committed_commit", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "committed_commit IS NULL OR committed_commit ~ '^[0-9a-f]{40}$'",
            name="committed_commit_shape",
        ),
    )
    op.create_table(
        "prompt_workspace_files",
        sa.Column(
            "workspace_id",
            sa.Uuid(),
            sa.ForeignKey("prompt_workspaces.workspace_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("path", sa.Text(), primary_key=True),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("base_blob_sha", sa.Text(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("size_bytes >= 0", name="size_nonnegative"),
        sa.CheckConstraint("base_blob_sha ~ '^[0-9a-f]{40}$'", name="blob_sha_shape"),
        sa.CheckConstraint(
            f"digest IS NULL OR digest ~ '{_DIGEST}'", name="digest_format"
        ),
    )
    op.create_table(
        "prompt_workspace_drafts",
        sa.Column(
            "workspace_id",
            sa.Uuid(),
            sa.ForeignKey("prompt_workspaces.workspace_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("path", sa.Text(), primary_key=True),
        sa.Column("task_id", sa.Uuid(), sa.ForeignKey("tasks.task_id"), nullable=False),
        sa.Column(
            "draft_id",
            sa.Uuid(),
            sa.ForeignKey("task_drafts.draft_id", ondelete="CASCADE"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    """Drop the three tables; the drafts and CAS objects stay."""
    op.drop_table("prompt_workspace_drafts")
    op.drop_table("prompt_workspace_files")
    op.drop_table("prompt_workspaces")
