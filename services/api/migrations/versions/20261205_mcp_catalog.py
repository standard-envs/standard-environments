"""Create the MCP server catalogue: one row per server, and every archive it has held.
Revision ID: 3d4d76e7d34b."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "3d4d76e7d34b"
down_revision = "b5d7e328da7d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create both tables empty; `ge-ingest mcp-catalog-sync` fills them."""
    op.create_table(
        "mcp_catalog_servers",
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("group_name", sa.Text(), nullable=False),
        sa.Column("language", sa.Text(), nullable=False),
        sa.Column("transport", sa.Text(), nullable=False),
        sa.Column("upstream", sa.Text(), nullable=True),
        sa.Column("version_or_pin", sa.Text(), nullable=True),
        sa.Column("tool_count", sa.Integer(), nullable=True),
        sa.Column("needs_credentials", sa.Boolean(), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("license", sa.Text(), nullable=True),
        sa.Column("tool_names", ARRAY(sa.Text()), server_default="{}", nullable=False),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint("digest ~ '^sha256:[a-f0-9]{64}$'", name="digest_format"),
        sa.PrimaryKeyConstraint("slug", name=op.f("pk_mcp_catalog_servers")),
    )
    op.create_table(
        "mcp_catalog_versions",
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint("digest ~ '^sha256:[a-f0-9]{64}$'", name="digest_format"),
        sa.ForeignKeyConstraint(
            ["slug"],
            ["mcp_catalog_servers.slug"],
            name=op.f("fk_mcp_catalog_versions_slug"),
        ),
        sa.PrimaryKeyConstraint("slug", "digest", name=op.f("pk_mcp_catalog_versions")),
    )


def downgrade() -> None:
    """Drop both tables; their archives stay in CAS, which deletes nothing."""
    op.drop_table("mcp_catalog_versions")
    op.drop_table("mcp_catalog_servers")
