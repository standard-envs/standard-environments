"""A repository benchmark's prompt workspace: edits to its skills and templates kept on
the platform, and the task drafts that hold its edited instructions."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp, created_at, digest_check


class PromptWorkspace(Base):
    """One benchmark's workspace; its edits outlive imports, and `import_id` is the
    import whose task versions its drafts sit on."""

    __tablename__ = "prompt_workspaces"
    __table_args__ = (
        sa.CheckConstraint(
            "committed_commit IS NULL OR committed_commit ~ '^[0-9a-f]{40}$'",
            name="committed_commit_shape",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    benchmark_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    import_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("repo_imports.import_id", ondelete="SET NULL")
    )
    #: The overlay of the committed skills built at `committed_commit`, reused until
    #: the benchmark's import moves to another commit.
    committed_overlay_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("skill_overlays.overlay_id", ondelete="SET NULL")
    )
    committed_commit: Mapped[str | None] = mapped_column(sa.Text)
    #: A digest of the members that overlay was built from; a different one rebuilds it.
    committed_members: Mapped[str | None] = mapped_column(sa.Text)
    #: Skill folders (or folders of them) the owner picked; None reads `se.toml`.
    picked_skills: Mapped[list[str] | None] = mapped_column(sa.ARRAY(sa.Text))
    #: Other prompt files or globs the owner picked, beside `picked_skills`.
    picked_files: Mapped[list[str] | None] = mapped_column(sa.ARRAY(sa.Text))
    #: The pull request the workspace opened; pushes add commits while it is open.
    pr_number: Mapped[int | None] = mapped_column(sa.Integer)
    pr_url: Mapped[str | None] = mapped_column(sa.Text)
    pr_branch: Mapped[str | None] = mapped_column(sa.Text)
    #: The default-branch commit `pr_branch` was cut from: each push's tree base.
    pr_base_commit: Mapped[str | None] = mapped_column(sa.Text)
    #: The paths the last push wrote, so a later push can put a discarded one back.
    pr_paths: Mapped[list[str] | None] = mapped_column(sa.ARRAY(sa.Text))
    content_revision: Mapped[int] = mapped_column(
        sa.BigInteger, nullable=False, server_default=sa.text("0")
    )
    #: The issue the last refinement applied here set out to fix; a launch of these
    #: drafts names it as its origin.
    origin_issue_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("improvement_issues.issue_id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = created_at()


class PromptWorkspaceFile(Base):
    """One edited skill or template file: its full content in CAS and the blob sha it
    was edited from, so a later commit that changed it upstream shows."""

    __tablename__ = "prompt_workspace_files"
    __table_args__ = (
        sa.CheckConstraint("size_bytes >= 0", name="size_nonnegative"),
        sa.CheckConstraint("base_blob_sha ~ '^[0-9a-f]{40}$'", name="blob_sha_shape"),
        digest_check("digest"),
    )

    workspace_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("prompt_workspaces.workspace_id", ondelete="CASCADE"),
        primary_key=True,
    )
    path: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    size_bytes: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    base_blob_sha: Mapped[str] = mapped_column(sa.Text, nullable=False)
    updated_at: Mapped[datetime] = created_at()


class PromptWorkspaceDraft(Base):
    """A task folder whose `instruction.md` the workspace edited: the draft that holds
    the edit and the task version it is based on."""

    __tablename__ = "prompt_workspace_drafts"

    workspace_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("prompt_workspaces.workspace_id", ondelete="CASCADE"),
        primary_key=True,
    )
    #: The task folder in the repository, as `repo_import_tasks.path` spells it.
    path: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    task_id: Mapped[UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("tasks.task_id"), nullable=False
    )
    draft_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("task_drafts.draft_id", ondelete="CASCADE"),
        nullable=False,
    )


class PromptWorkspaceView(Base):
    """One user's ticks on one benchmark's prompts: the files open to edit and the
    tasks picked for a bulk edit, so they come back on the next visit anywhere."""

    __tablename__ = "prompt_workspace_views"
    # The primary key leads with the user; a benchmark delete cascades by this one.
    __table_args__ = (
        sa.Index("ix_prompt_workspace_views_benchmark_id", "benchmark_id"),
    )

    user_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="CASCADE"),
        primary_key=True,
    )
    benchmark_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"),
        primary_key=True,
    )
    open_paths: Mapped[list[str]] = mapped_column(
        sa.ARRAY(sa.Text), nullable=False, server_default=sa.text("'{}'")
    )
    selected_task_ids: Mapped[list[UUID]] = mapped_column(
        sa.ARRAY(sa.Uuid), nullable=False, server_default=sa.text("'{}'")
    )
    updated_at: Mapped[datetime] = mapped_column(
        Timestamp, nullable=False, server_default=sa.func.now()
    )
