"""Keep each import's prompt tree and manifest, and repository blobs copied into CAS."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "e7a1c93b5d20"
down_revision = "c4d81e2f6a90"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add each import's kept tree and manifest, and the blob-to-CAS rows."""
    op.create_table(
        "repo_import_trees",
        sa.Column("import_id", sa.Uuid(), nullable=False),
        sa.Column("tree", postgresql.JSONB(), nullable=False),
        sa.Column("manifest", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("jsonb_typeof(tree) = 'array'", name="tree_array"),
        sa.CheckConstraint("jsonb_typeof(manifest) = 'object'", name="manifest_object"),
        sa.ForeignKeyConstraint(
            ["import_id"], ["repo_imports.import_id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("import_id"),
    )
    op.create_table(
        "repo_blob_objects",
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("blob_sha", sa.Text(), nullable=False),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("blob_sha ~ '^[0-9a-f]{40}$'", name="blob_sha_shape"),
        sa.CheckConstraint("size_bytes >= 0", name="size_nonnegative"),
        sa.CheckConstraint(
            "digest IS NULL OR digest ~ '^sha256:[a-f0-9]{64}$'", name="digest_format"
        ),
        sa.ForeignKeyConstraint(
            ["source_id"], ["repo_sources.source_id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("source_id", "blob_sha"),
    )


def downgrade() -> None:
    """Drop the cache; the CAS copies stay, and reads go back to GitHub."""
    op.drop_table("repo_blob_objects")
    op.drop_table("repo_import_trees")
