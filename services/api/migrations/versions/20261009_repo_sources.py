"""Record GitHub App installation grants and the repositories users connect."""

import sqlalchemy as sa
from alembic import op

revision = "c6d1a8e3f027"
down_revision = "5b8e2c71d4a9"
branch_labels = None
depends_on = None

_FULL_NAME = r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"


def upgrade() -> None:
    """Create `github_installation_grants` and `repo_sources`."""
    op.create_table(
        "github_installation_grants",
        sa.Column(
            "user_id",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("installation_id", sa.BigInteger(), primary_key=True),
        sa.Column("account_login", sa.Text(), nullable=False),
        sa.Column("account_type", sa.Text(), nullable=False),
        sa.Column("github_user_id", sa.BigInteger(), nullable=False),
        sa.Column("repository_ids", sa.ARRAY(sa.BigInteger()), nullable=False),
        sa.Column(
            "verified_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "account_type IN ('User', 'Organization')", name="account_type_known"
        ),
    )
    op.create_table(
        "repo_sources",
        sa.Column("source_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "owner_id",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("installation_id", sa.BigInteger(), nullable=False),
        sa.Column("github_repo_id", sa.BigInteger(), nullable=False),
        sa.Column("full_name", sa.Text(), nullable=False),
        sa.Column("default_branch", sa.Text(), nullable=False),
        sa.Column("github_user_id", sa.BigInteger(), nullable=False),
        sa.Column("manifest_path", sa.Text(), server_default="ge.toml", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.UniqueConstraint("owner_id", "github_repo_id", name="one_per_owner"),
        sa.CheckConstraint(f"full_name ~ '{_FULL_NAME}'", name="full_name_shape"),
        sa.CheckConstraint(
            "char_length(manifest_path) BETWEEN 1 AND 255"
            " AND manifest_path !~ '(^/|\\.\\.)'",
            name="manifest_path_relative",
        ),
    )
    op.create_index(
        "ix_repo_sources_owner_created", "repo_sources", ["owner_id", "created_at"]
    )


def downgrade() -> None:
    """Drop both tables; nothing outside the database refers to them."""
    op.drop_index("ix_repo_sources_owner_created", table_name="repo_sources")
    op.drop_table("repo_sources")
    op.drop_table("github_installation_grants")
