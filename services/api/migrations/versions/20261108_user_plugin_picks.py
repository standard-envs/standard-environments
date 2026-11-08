"""Each person's own pick for a plugin open to everyone, seeded from the saved picks."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "b3e7d91f4a26"
down_revision = "c4a81e72d5b9"
branch_labels = None
depends_on = None

COLUMNS = "agent, model, picked_model, agent_options, credential_id"


def upgrade() -> None:
    """Add the table and give each saved Everyone pick to its credential's owner."""
    op.create_table(
        "user_plugin_picks",
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("plugin", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("agent", sa.Text(), nullable=True),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("picked_model", sa.Text(), nullable=True),
        sa.Column(
            "agent_options",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("credential_id", sa.Uuid(), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.user_id"],
            name=op.f("fk_user_plugin_picks_user_id"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["credential_id"],
            ["user_credentials.credential_id"],
            name=op.f("fk_user_plugin_picks_credential_id"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint(
            "user_id", "plugin", "role", name=op.f("pk_user_plugin_picks")
        ),
    )
    op.execute(
        f"""
        INSERT INTO user_plugin_picks (user_id, plugin, role, {COLUMNS})
        SELECT c.user_id, s.plugin, 'default',
               s.agent, s.model, s.picked_model, s.agent_options, s.credential_id
        FROM plugin_settings s
        JOIN user_credentials c ON c.credential_id = s.credential_id
        WHERE s.launch = 'everyone' AND c.revoked_at IS NULL
        """
    )
    op.execute(
        f"""
        INSERT INTO user_plugin_picks (user_id, plugin, role, {COLUMNS})
        SELECT c.user_id, r.plugin, r.role,
               r.agent, r.model, r.picked_model, r.agent_options, r.credential_id
        FROM plugin_role_settings r
        JOIN plugin_settings s ON s.plugin = r.plugin
        JOIN user_credentials c ON c.credential_id = r.credential_id
        WHERE s.launch = 'everyone' AND c.revoked_at IS NULL
        """
    )


def downgrade() -> None:
    """Drop the table; launches read the admin's saved picks again."""
    op.drop_table("user_plugin_picks")
