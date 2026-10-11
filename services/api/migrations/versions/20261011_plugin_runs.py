"""An analysis may be launched in the app as a plugin run, and each plugin has admin
settings: who may launch it, and the agent, model and credential its runs use."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "a3f5c8e1d924"
down_revision = "a3c8e1f0b7d2"
branch_labels = None
depends_on = None

CHECKS = (
    ("status_known", "status IN ('queued', 'ready', 'failed', 'cancelled')"),
    ("ready_has_tree", "(status = 'ready') = (manifest_digest IS NOT NULL)"),
    (
        "tree_columns_together",
        "(manifest_digest IS NULL) = (file_count IS NULL) "
        "AND (file_count IS NULL) = (unpacked_bytes IS NULL)",
    ),
)
TREE_COLUMNS = ("manifest_digest", "file_count", "unpacked_bytes")


def upgrade() -> None:
    """Every existing analysis is `ready`; a launched one is `queued` until filed."""
    op.add_column(
        "analyses",
        sa.Column(
            "status", sa.Text(), nullable=False, server_default=sa.text("'ready'")
        ),
    )
    op.add_column(
        "analyses",
        sa.Column(
            "job_id",
            sa.Uuid(),
            sa.ForeignKey("job_submissions.job_id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    for column in ("agent", "error"):
        op.add_column("analyses", sa.Column(column, sa.Text(), nullable=True))
    for column in TREE_COLUMNS:
        op.alter_column("analyses", column, nullable=True)
    for name, condition in CHECKS:
        op.create_check_constraint(op.f(f"ck_analyses_{name}"), "analyses", condition)
    op.create_index("ix_analyses_job", "analyses", ["job_id"])
    op.create_table(
        "plugin_settings",
        sa.Column("plugin", sa.Text(), primary_key=True),
        sa.Column(
            "launch", sa.Text(), nullable=False, server_default=sa.text("'everyone'")
        ),
        sa.Column("agent", sa.Text(), nullable=True),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("gateway", sa.Text(), nullable=True),
        sa.Column(
            "agent_options",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("harness_version", sa.Text(), nullable=True),
        sa.Column("compaction", sa.Boolean(), nullable=True),
        sa.Column(
            "exact", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column("picked_model", sa.Text(), nullable=True),
        sa.Column(
            "credential_id",
            sa.Uuid(),
            sa.ForeignKey("user_credentials.credential_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "updated_by",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "launch IN ('everyone', 'admins', 'off')",
            name=op.f("ck_plugin_settings_launch_known"),
        ),
    )


def downgrade() -> None:
    """Drop launched analyses that never filed a report, then the launch columns."""
    op.drop_table("plugin_settings")
    op.drop_index("ix_analyses_job", table_name="analyses")
    for name, _ in CHECKS:
        op.drop_constraint(op.f(f"ck_analyses_{name}"), "analyses", type_="check")
    op.execute("DELETE FROM analyses WHERE manifest_digest IS NULL")
    for column in TREE_COLUMNS:
        op.alter_column("analyses", column, nullable=False)
    for column in ("error", "agent", "job_id", "status"):
        op.drop_column("analyses", column)
