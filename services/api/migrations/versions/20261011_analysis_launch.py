"""An analysis may be launched in the app: status, job and key columns, and plugins."""

import sqlalchemy as sa
from alembic import op

revision = "b81d5c3f0a62"
down_revision = "e4b7c2a91d35"
branch_labels = None
depends_on = None

CHECKS = (
    ("status_known", "status IN ('queued', 'ready', 'failed')"),
    ("ready_has_tree", "(status = 'ready') = (manifest_digest IS NOT NULL)"),
    (
        "tree_columns_together",
        "(manifest_digest IS NULL) = (file_count IS NULL) "
        "AND (file_count IS NULL) = (unpacked_bytes IS NULL)",
    ),
)
TREE_COLUMNS = ("manifest_digest", "file_count", "unpacked_bytes")


def upgrade() -> None:
    """Every existing analysis is `ready`; a launched one is `queued` until filled."""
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
            sa.ForeignKey(
                "job_submissions.job_id",
                ondelete="SET NULL",
                name="fk_analyses_job_id",
            ),
            nullable=True,
        ),
    )
    for column in ("agent", "error", "key_prefix"):
        op.add_column("analyses", sa.Column(column, sa.Text(), nullable=True))
    for column in TREE_COLUMNS:
        op.alter_column("analyses", column, nullable=True)
    for name, condition in CHECKS:
        op.create_check_constraint(op.f(f"ck_analyses_{name}"), "analyses", condition)
    op.create_index("ix_analyses_job", "analyses", ["job_id"])
    op.create_table(
        "analysis_plugins",
        sa.Column("name", sa.Text(), primary_key=True),
        sa.Column(
            "skill_overlay_id",
            sa.Uuid(),
            sa.ForeignKey("skill_overlays.overlay_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("folder", sa.Text(), nullable=False),
        sa.Column("version", sa.Text(), nullable=False),
        sa.Column("agents", sa.ARRAY(sa.Text()), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "cardinality(agents) > 0", name=op.f("ck_analysis_plugins_agents_present")
        ),
    )


def downgrade() -> None:
    """Drop launched analyses that never stored a tree, then the launch columns."""
    op.drop_table("analysis_plugins")
    op.drop_index("ix_analyses_job", table_name="analyses")
    for name, _ in CHECKS:
        op.drop_constraint(op.f(f"ck_analyses_{name}"), "analyses", type_="check")
    op.execute("DELETE FROM analyses WHERE manifest_digest IS NULL")
    for column in TREE_COLUMNS:
        op.alter_column("analyses", column, nullable=False)
    for column in ("key_prefix", "error", "agent", "job_id", "status"):
        op.drop_column("analyses", column)
