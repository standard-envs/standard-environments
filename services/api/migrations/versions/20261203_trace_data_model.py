"""Create private trace folders, reader grants, groups and agent lanes."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a4c8e2f6b9d1"
down_revision: str | None = "682208f07284"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the four trace tables with inherited access and same-group parents."""
    op.create_table(
        "trace_folders",
        sa.Column("folder_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "owner_id",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.UniqueConstraint("owner_id", "name"),
    )
    op.create_table(
        "trace_folder_shares",
        sa.Column(
            "folder_id",
            sa.Uuid(),
            sa.ForeignKey("trace_folders.folder_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "user_id",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            primary_key=True,
        ),
    )
    op.create_index(
        "ix_trace_folder_shares_user_id_folder_id",
        "trace_folder_shares",
        ["user_id", "folder_id"],
    )
    op.create_table(
        "trace_groups",
        sa.Column("group_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "folder_id",
            sa.Uuid(),
            sa.ForeignKey("trace_folders.folder_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default="uploaded", nullable=False),
        sa.Column("failure", sa.Text(), nullable=True),
        sa.Column("upload_manifest_digest", sa.Text(), nullable=True),
        sa.Column(
            "uploaded_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "byte_count", sa.BigInteger(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "lane_count", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.CheckConstraint(
            "source IN "
            "('claude-code', 'codex', 'antigravity', 'cursor', 'harbor', 'mixed')",
            name="source_allowed",
        ),
        sa.CheckConstraint(
            "status IN ('uploaded', 'converting', 'ready', 'failed')",
            name="status_allowed",
        ),
        sa.CheckConstraint("byte_count >= 0", name="byte_count_nonnegative"),
        sa.CheckConstraint("lane_count >= 0", name="lane_count_nonnegative"),
        sa.CheckConstraint(
            "upload_manifest_digest IS NULL OR "
            "upload_manifest_digest ~ '^sha256:[a-f0-9]{64}$'",
            name="upload_manifest_digest_format",
        ),
    )
    op.create_index(
        "ix_trace_groups_folder_id_uploaded_at",
        "trace_groups",
        ["folder_id", "uploaded_at"],
    )
    op.create_table(
        "trace_lanes",
        sa.Column("lane_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "group_id",
            sa.Uuid(),
            sa.ForeignKey("trace_groups.group_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("parent_lane_id", sa.Uuid(), nullable=True),
        sa.Column("agent_id", sa.Text(), nullable=True),
        sa.Column("harness", sa.Text(), nullable=False),
        sa.Column("native_digest", sa.Text(), nullable=False),
        sa.Column("atif_digest", sa.Text(), nullable=True),
        sa.Column(
            "event_count", sa.BigInteger(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("depth", sa.Integer(), nullable=False),
        sa.UniqueConstraint("group_id", "lane_id"),
        sa.ForeignKeyConstraint(
            ["group_id", "parent_lane_id"],
            ["trace_lanes.group_id", "trace_lanes.lane_id"],
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "parent_lane_id IS NULL OR parent_lane_id <> lane_id",
            name="parent_not_self",
        ),
        sa.CheckConstraint("depth >= 0", name="depth_nonnegative"),
        sa.CheckConstraint(
            "(parent_lane_id IS NULL AND depth = 0) OR "
            "(parent_lane_id IS NOT NULL AND depth > 0)",
            name="parent_depth_matches",
        ),
        sa.CheckConstraint("event_count >= 0", name="event_count_nonnegative"),
        sa.CheckConstraint(
            "started_at IS NULL OR ended_at IS NULL OR ended_at >= started_at",
            name="timestamps_ordered",
        ),
        sa.CheckConstraint(
            "native_digest IS NULL OR native_digest ~ '^sha256:[a-f0-9]{64}$'",
            name="native_digest_format",
        ),
        sa.CheckConstraint(
            "atif_digest IS NULL OR atif_digest ~ '^sha256:[a-f0-9]{64}$'",
            name="atif_digest_format",
        ),
    )
    op.create_index(
        "uq_trace_lanes_group_lead",
        "trace_lanes",
        ["group_id"],
        unique=True,
        postgresql_where=sa.text("parent_lane_id IS NULL"),
    )


def downgrade() -> None:
    """Remove the trace tables in reverse dependency order."""
    op.drop_index("uq_trace_lanes_group_lead", table_name="trace_lanes")
    op.drop_table("trace_lanes")
    op.drop_index("ix_trace_groups_folder_id_uploaded_at", table_name="trace_groups")
    op.drop_table("trace_groups")
    op.drop_index(
        "ix_trace_folder_shares_user_id_folder_id", table_name="trace_folder_shares"
    )
    op.drop_table("trace_folder_shares")
    op.drop_table("trace_folders")
