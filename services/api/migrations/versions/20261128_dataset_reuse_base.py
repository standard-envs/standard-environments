"""Pin the registered dataset run's verified publication predecessor."""

import sqlalchemy as sa
from alembic import op

revision = "e63b5d8c41a9"
down_revision = "c17a6f4b92de"
branch_labels = None
depends_on = None

TABLE = "dataset_pipeline_runs"


def upgrade() -> None:
    """Existing runs start undecided."""
    op.add_column(
        TABLE,
        sa.Column(
            "reuse_base_decided",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(TABLE, sa.Column("reuse_base_dataset_id", sa.Uuid()))
    op.add_column(TABLE, sa.Column("reuse_base_manifest_digest", sa.Text()))
    op.create_foreign_key(
        None,
        TABLE,
        "canonical_dataset_publications",
        ["reuse_base_dataset_id"],
        ["dataset_id"],
        ondelete="RESTRICT",
    )
    op.create_check_constraint(
        "reuse_base_complete",
        TABLE,
        "(reuse_base_dataset_id IS NULL AND reuse_base_manifest_digest IS NULL) OR "
        "(reuse_base_decided AND reuse_base_dataset_id IS NOT NULL "
        "AND reuse_base_manifest_digest IS NOT NULL)",
    )
    op.create_check_constraint(
        "reuse_base_manifest_digest_format",
        TABLE,
        "reuse_base_manifest_digest IS NULL OR "
        "reuse_base_manifest_digest ~ '^sha256:[0-9a-f]{64}$'",
    )


def downgrade() -> None:
    """Drop the pin without changing any publication or other run fact."""
    op.drop_column(TABLE, "reuse_base_manifest_digest")
    op.drop_column(TABLE, "reuse_base_dataset_id")
    op.drop_column(TABLE, "reuse_base_decided")
