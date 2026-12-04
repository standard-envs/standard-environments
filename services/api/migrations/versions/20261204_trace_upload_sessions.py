"""Extend upload_sessions with trace_group kind, folder target, and group link."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c7e9a3d5f1b4"
down_revision: str | None = "b8c3d5e7f901"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_CONSTRAINTS = (
    "fk_upload_sessions_folder_id",
    "fk_upload_sessions_trace_group_id",
    "ck_upload_sessions_kind_allowed",
    "ck_upload_sessions_trace_fields_match_kind",
)


def upgrade() -> None:
    """Add trace_group columns, lead_path, and resumable NOT VALID constraints."""
    op.add_column(
        "trace_groups",
        sa.Column("lead_path", sa.Text(), nullable=True),
        if_not_exists=True,
    )
    op.add_column(
        "upload_sessions",
        sa.Column(
            "kind",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'task'"),
        ),
        if_not_exists=True,
    )
    op.add_column(
        "upload_sessions",
        sa.Column("folder_name", sa.Text(), nullable=True),
        if_not_exists=True,
    )
    op.add_column(
        "upload_sessions",
        sa.Column("folder_id", sa.Uuid(), nullable=True),
        if_not_exists=True,
    )
    op.add_column(
        "upload_sessions",
        sa.Column("trace_label", sa.Text(), nullable=True),
        if_not_exists=True,
    )
    op.add_column(
        "upload_sessions",
        sa.Column("trace_group_id", sa.Uuid(), nullable=True),
        if_not_exists=True,
    )
    for name in _CONSTRAINTS:
        op.execute(f"ALTER TABLE upload_sessions DROP CONSTRAINT IF EXISTS {name}")
    op.create_foreign_key(
        op.f("fk_upload_sessions_folder_id"),
        "upload_sessions",
        "trace_folders",
        ["folder_id"],
        ["folder_id"],
        ondelete="SET NULL",
        postgresql_not_valid=True,
    )
    op.create_foreign_key(
        op.f("fk_upload_sessions_trace_group_id"),
        "upload_sessions",
        "trace_groups",
        ["trace_group_id"],
        ["group_id"],
        ondelete="SET NULL",
        postgresql_not_valid=True,
    )
    op.create_check_constraint(
        op.f("ck_upload_sessions_kind_allowed"),
        "upload_sessions",
        "kind IN ('task', 'trace_group')",
        postgresql_not_valid=True,
    )
    op.create_check_constraint(
        op.f("ck_upload_sessions_trace_fields_match_kind"),
        "upload_sessions",
        "(kind = 'task' AND folder_name IS NULL AND folder_id IS NULL "
        "AND trace_label IS NULL AND trace_group_id IS NULL) OR "
        "(kind = 'trace_group' AND task_name IS NULL AND task_id IS NULL "
        "AND NOT (folder_name IS NOT NULL AND folder_id IS NOT NULL))",
        postgresql_not_valid=True,
    )
    # Commit NOT VALID adds first so VALIDATE runs under SHARE UPDATE EXCLUSIVE.
    with op.get_context().autocommit_block():
        for name in _CONSTRAINTS:
            op.execute(f"ALTER TABLE upload_sessions VALIDATE CONSTRAINT {name}")


def downgrade() -> None:
    """Remove trace_group constraints, FKs, and columns from upload_sessions."""
    op.drop_constraint(
        op.f("ck_upload_sessions_trace_fields_match_kind"),
        "upload_sessions",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_upload_sessions_kind_allowed"),
        "upload_sessions",
        type_="check",
    )
    op.drop_constraint(
        op.f("fk_upload_sessions_trace_group_id"),
        "upload_sessions",
        type_="foreignkey",
    )
    op.drop_constraint(
        op.f("fk_upload_sessions_folder_id"),
        "upload_sessions",
        type_="foreignkey",
    )
    op.drop_column("upload_sessions", "trace_group_id")
    op.drop_column("upload_sessions", "trace_label")
    op.drop_column("upload_sessions", "folder_id")
    op.drop_column("upload_sessions", "folder_name")
    op.drop_column("upload_sessions", "kind")
    op.drop_column("trace_groups", "lead_path")
