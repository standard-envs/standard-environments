"""Plugin runs and Task QA sessions on an own-key API key go through the gateway."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "b7e2c95a4d10"
down_revision = "a8d41f6c0e92"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create `plugin_run_gateway_routes`, one row per gateway-routed plugin run."""
    op.create_table(
        "plugin_run_gateway_routes",
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("gateway_id", sa.Text(), nullable=False),
        sa.Column("key_alias", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("cli_model", sa.Text(), nullable=False),
        sa.Column("protocol", sa.Text(), nullable=False),
        sa.Column("token_id", sa.Text(), nullable=True),
        sa.Column("secret_ref", sa.Text(), nullable=False),
        sa.Column("credential_id", sa.Uuid(), nullable=False),
        sa.Column("credential_secret_ref", sa.Text(), nullable=False),
        sa.Column(
            "provider",
            postgresql.ENUM(name="credential_provider", create_type=False),
            nullable=False,
        ),
        sa.Column("upstream_model", sa.Text(), nullable=False),
        sa.Column("deployment_alias", sa.Text(), nullable=False),
        sa.Column("input_cost_per_token", sa.Float(), nullable=False),
        sa.Column("output_cost_per_token", sa.Float(), nullable=False),
        sa.Column("cache_read_input_token_cost", sa.Float(), nullable=True),
        sa.Column("cache_creation_input_token_cost", sa.Float(), nullable=True),
        sa.Column("catalog_endpoint", sa.Text(), nullable=True),
        sa.Column("catalog_observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("minted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "protocol IN ('openai_compatible', 'anthropic_compatible')",
            name=op.f("ck_plugin_run_gateway_routes_protocol_supported"),
        ),
        sa.ForeignKeyConstraint(
            ["credential_id"],
            ["user_credentials.credential_id"],
            name=op.f("fk_plugin_run_gateway_routes_credential_id"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("run_id", name=op.f("pk_plugin_run_gateway_routes")),
        sa.UniqueConstraint(
            "key_alias", name=op.f("uq_plugin_run_gateway_routes_key_alias")
        ),
        sa.UniqueConstraint(
            "token_id", name=op.f("uq_plugin_run_gateway_routes_token_id")
        ),
        sa.UniqueConstraint(
            "secret_ref", name=op.f("uq_plugin_run_gateway_routes_secret_ref")
        ),
    )
    op.create_index(
        "ix_plugin_run_gateway_routes_pending_release",
        "plugin_run_gateway_routes",
        ["ended_at"],
        postgresql_where=sa.text("ended_at IS NOT NULL AND released_at IS NULL"),
    )


def downgrade() -> None:
    """Drop the table; plugin runs then take their key directly again."""
    op.drop_table("plugin_run_gateway_routes")
