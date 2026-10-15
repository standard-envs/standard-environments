"""Deleted analyses' report roots, kept until the content-store sweep reclaims them."""

import sqlalchemy as sa
from alembic import op

revision = "5289f1dea6c8"
down_revision = "e4a9c720b136"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the table the analysis delete writes and the sweep reads."""
    op.create_table(
        "deleted_analysis_trees",
        sa.Column("manifest_digest", sa.Text(), nullable=False),
        sa.Column(
            "deleted_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "manifest_digest ~ '^sha256:[a-f0-9]{64}$'",
            name=op.f("ck_deleted_analysis_trees_manifest_digest_shape"),
        ),
        sa.PrimaryKeyConstraint(
            "manifest_digest", name=op.f("pk_deleted_analysis_trees")
        ),
    )


def downgrade() -> None:
    """Drop the table; roots it still named stay in the store as unknown objects."""
    op.drop_table("deleted_analysis_trees")
