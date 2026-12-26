"""Link one workflow lane to an explicit repository and folder (STA-1635)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "6b4d2e8a91c5"
down_revision: str | None = "c4a7e19d35f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2s'"


def upgrade() -> None:
    """Add one empty lane-link table; workflow_repositories stays unchanged."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.create_table(
        "workflow_lane_repositories",
        sa.Column(
            "workflow_id",
            sa.Uuid(),
            sa.ForeignKey("trace_folders.folder_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("lane", sa.Text(), primary_key=True),
        sa.Column(
            "source_id",
            sa.Uuid(),
            sa.ForeignKey("repo_sources.source_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("folder", sa.Text(), nullable=False),
        sa.Column(
            "linked_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint("lane <> ''", name="lane_not_empty"),
        sa.CheckConstraint(
            r"folder = '' OR folder !~ '(^|/)\.{0,2}(/|$)'",
            name="folder_inside_repository",
        ),
    )
    op.create_index(
        "ix_workflow_lane_repositories_source_id",
        "workflow_lane_repositories",
        ["source_id"],
    )


def downgrade() -> None:
    """Drop lane links; workflow links, workflows and repositories stay."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.drop_table("workflow_lane_repositories")
