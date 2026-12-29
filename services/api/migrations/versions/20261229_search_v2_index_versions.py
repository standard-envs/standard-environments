"""Record published Search v2 pairs independently of the legacy catalog index."""

import sqlalchemy as sa
from alembic import op

revision = "e7c153e1bd42"
down_revision = "d3a8b62f10ce"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Let each reader find its newest compatible manifest after a listener gap."""
    op.create_table(
        "search_v2_index_versions",
        sa.Column("manifest_digest", sa.Text(), primary_key=True),
        sa.Column("artifact_digest", sa.Text(), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("normalizer_version", sa.Integer(), nullable=False),
        sa.Column("taxonomy_version", sa.Text(), nullable=False),
        sa.Column("content_generation", sa.BigInteger(), nullable=False),
        sa.Column("access_generation", sa.BigInteger(), nullable=False),
        sa.Column("benchmark_count", sa.Integer(), nullable=False),
        sa.Column("task_count", sa.Integer(), nullable=False),
        sa.Column("membership_count", sa.Integer(), nullable=False),
        sa.Column("unpacked_bytes", sa.BigInteger(), nullable=False),
        sa.Column("built_at", sa.DateTime(timezone=True), nullable=False),
        *(
            sa.CheckConstraint(
                f"{column} IS NULL OR {column} ~ '^sha256:[a-f0-9]{{64}}$'",
                name=f"{column}_format",
            )
            for column in ("manifest_digest", "artifact_digest", "taxonomy_version")
        ),
    )
    op.create_index(
        "ix_search_v2_index_versions_latest",
        "search_v2_index_versions",
        [
            "schema_version",
            "normalizer_version",
            "taxonomy_version",
            "content_generation",
            "built_at",
            "manifest_digest",
        ],
    )


def downgrade() -> None:
    """Drop v2 publication metadata, leaving the CAS and input revisions intact."""
    op.drop_table("search_v2_index_versions")
