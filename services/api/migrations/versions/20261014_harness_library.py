"""Private immutable harness source versions."""

import sqlalchemy as sa
from alembic import op

revision = "f36b7a91c204"
down_revision = "5e7a1c2d9b40"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Index owned source archives without storing source bytes in Postgres."""
    op.create_table(
        "harness_versions",
        sa.Column("version_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "owner_id", sa.Text(), sa.ForeignKey("users.user_id"), nullable=False
        ),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("parent", sa.Text()),
        sa.Column("entrypoint", sa.Text()),
        sa.Column("requirements", sa.Text()),
        sa.Column("source_id", sa.Uuid()),
        sa.Column("provenance", sa.Text(), nullable=False),
        sa.Column("upstream_url", sa.Text()),
        sa.Column("upstream_revision", sa.Text()),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("owner_id", "name", "digest", "provenance"),
        sa.CheckConstraint("digest ~ '^sha256:[a-f0-9]{64}$'", name="digest_format"),
    )
    op.create_index(
        "ix_harness_versions_owner_name_created",
        "harness_versions",
        ["owner_id", "name", "created_at"],
    )


def downgrade() -> None:
    """Remove the version index; retained CAS objects are unaffected."""
    op.drop_table("harness_versions")
