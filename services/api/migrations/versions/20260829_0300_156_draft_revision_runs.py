"""Bind ordinary Harbor runs to exact authoring revisions."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "156a1b2c3d4e"
down_revision: str | Sequence[str] | None = "155b1c2d3e4f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "draft_revision_runs",
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("revision_id", sa.Uuid(), nullable=False),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "digest IS NULL OR digest ~ '^sha256:[0-9a-f]{64}$'",
            name="digest_format",
        ),
        sa.ForeignKeyConstraint(
            ["job_id"], ["job_submissions.job_id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["revision_id", "digest"],
            ["draft_revisions.revision_id", "draft_revisions.harbor_digest"],
            name="fk_draft_revision_runs_revision_digest",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("job_id"),
    )
    op.create_index(
        "ix_draft_revision_runs_revision_id",
        "draft_revision_runs",
        ["revision_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_draft_revision_runs_revision_id", table_name="draft_revision_runs"
    )
    op.drop_table("draft_revision_runs")
