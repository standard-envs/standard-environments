"""Store each source's default-branch eval sets and the marker an event sets stale."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "d5e6f7a8b9c0"
down_revision = "c83b7a149d52"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the snapshot and the time an event last invalidated it."""
    op.add_column(
        "repo_sources",
        sa.Column("snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.create_index("ix_repo_sources_github_repo", "repo_sources", ["github_repo_id"])
    op.create_index("ix_repo_sources_installation", "repo_sources", ["installation_id"])
    op.add_column(
        "repo_sources",
        sa.Column(
            "snapshot_stale_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=True,
        ),
    )


def downgrade() -> None:
    """Drop the stored snapshot and its invalidation time."""
    op.drop_column("repo_sources", "snapshot_stale_at")
    op.drop_column("repo_sources", "snapshot")
    op.drop_index("ix_repo_sources_installation", table_name="repo_sources")
    op.drop_index("ix_repo_sources_github_repo", table_name="repo_sources")
