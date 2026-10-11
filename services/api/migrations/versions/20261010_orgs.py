"""Organizations that own the `org` of task identities, and their members."""

import sqlalchemy as sa
from alembic import op

revision = "3f1c9d2e7a40"
down_revision = "6a36865f45b6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create `orgs` and `org_members`.

    Review note (task orgs): no backfill, by the principal's decision. An org another
    author already uses is unclaimable by anyone but an admin (`orgs._claim`), so a
    multi-author org is never won by whoever pushes first.
    """
    op.create_table(
        "orgs",
        sa.Column("name", sa.Text(), primary_key=True),
        sa.Column("display_name", sa.Text(), nullable=True),
        sa.Column("github_login", sa.Text(), nullable=True),
        sa.Column("github_installation_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "created_by",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("char_length(name) > 0", name="name_present"),
    )
    op.create_table(
        "org_members",
        sa.Column(
            "org",
            sa.Text(),
            sa.ForeignKey("orgs.name", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "user_id",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("role", sa.Text(), server_default="member", nullable=False),
        sa.Column(
            "added_by",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "added_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("role IN ('owner', 'member')", name="role_known"),
    )
    op.create_index("ix_org_members_user", "org_members", ["user_id"])
    op.create_index(
        "ix_github_installation_grants_installation",
        "github_installation_grants",
        ["installation_id"],
    )


def downgrade() -> None:
    """Drop `org_members` and `orgs`."""
    op.drop_index(
        "ix_github_installation_grants_installation",
        table_name="github_installation_grants",
    )
    op.drop_index("ix_org_members_user", table_name="org_members")
    op.drop_table("org_members")
    op.drop_table("orgs")
