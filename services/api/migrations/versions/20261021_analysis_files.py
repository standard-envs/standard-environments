"""One row per file of a ready analysis, so readers page rows instead of a manifest."""

import sqlalchemy as sa
from alembic import op

revision = "c4d81e2f6a90"
down_revision = "c4e81d27a9f5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the analysis file rows; older ready analyses are indexed on first read."""
    op.create_table(
        "analysis_files",
        sa.Column("analysis_id", sa.Uuid(), nullable=False),
        sa.Column("path", sa.Text(collation="C"), nullable=False),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("mode", sa.Integer(), nullable=False),
        sa.Column("narrative", sa.Boolean(), nullable=False),
        sa.CheckConstraint("char_length(path) > 0", name="path_present"),
        sa.CheckConstraint("size_bytes >= 0", name="size_nonnegative"),
        sa.ForeignKeyConstraint(
            ["analysis_id"], ["analyses.analysis_id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("analysis_id", "path"),
    )


def downgrade() -> None:
    """Drop the rows; the manifests they index stay in CAS."""
    op.drop_table("analysis_files")
