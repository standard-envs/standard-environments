"""Create `organization_invitations`, the pending invitations to organizations."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "e8b3f6a1d947"
down_revision = "4b7e92d1c6a3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the table, with one invitation per organization and lowercased email."""
    op.create_table(
        "organization_invitations",
        sa.Column(
            "invitation_id",
            sa.Uuid(),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "organization_id",
            sa.Uuid(),
            sa.ForeignKey("organizations.organization_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column(
            "role",
            postgresql.ENUM(name="organization_role", create_type=False),
            nullable=False,
        ),
        sa.Column(
            "invited_by",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "email = lower(btrim(email)) AND email <> ''",
            name=op.f("ck_organization_invitations_email_normalized"),
        ),
    )
    op.create_index(
        "uq_organization_invitations_email",
        "organization_invitations",
        ["email", "organization_id"],
        unique=True,
    )


def downgrade() -> None:
    """Drop the table and the invitations still pending in it."""
    op.drop_table("organization_invitations")
