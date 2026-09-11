"""Add durable CheaperInference user-funded gateway routes."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "c1b90f44d720"
down_revision = "f641a0d27e9b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(
            "ALTER TYPE credential_provider ADD VALUE IF NOT EXISTS 'cheaperinference'"
        )
        op.execute("ALTER TYPE gateway_kind ADD VALUE IF NOT EXISTS 'litellm_byok'")
    op.add_column(
        "job_gateway_routes",
        sa.Column(
            "funding_route", sa.Text(), server_default="platform", nullable=False
        ),
    )
    op.add_column(
        "job_gateway_routes", sa.Column("credential_id", sa.Uuid(), nullable=True)
    )
    op.add_column(
        "job_gateway_routes",
        sa.Column(
            "provider",
            postgresql.ENUM(name="credential_provider", create_type=False),
            nullable=True,
        ),
    )
    op.add_column(
        "job_gateway_routes", sa.Column("upstream_model", sa.Text(), nullable=True)
    )
    op.add_column(
        "job_gateway_routes", sa.Column("deployment_alias", sa.Text(), nullable=True)
    )
    op.add_column(
        "job_gateway_routes",
        sa.Column("input_cost_per_token", sa.Float(), nullable=True),
    )
    op.add_column(
        "job_gateway_routes",
        sa.Column("output_cost_per_token", sa.Float(), nullable=True),
    )
    op.add_column(
        "job_gateway_routes",
        sa.Column("cache_read_input_token_cost", sa.Float(), nullable=True),
    )
    op.add_column(
        "job_gateway_routes",
        sa.Column("cache_creation_input_token_cost", sa.Float(), nullable=True),
    )
    op.add_column(
        "job_gateway_routes", sa.Column("catalog_endpoint", sa.Text(), nullable=True)
    )
    op.add_column(
        "job_gateway_routes",
        sa.Column("catalog_observed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_foreign_key(
        op.f("fk_job_gateway_routes_credential_id_user_credentials"),
        "job_gateway_routes",
        "user_credentials",
        ["credential_id"],
        ["credential_id"],
        ondelete="RESTRICT",
    )
    op.create_unique_constraint(
        op.f("uq_job_gateway_routes_deployment_alias"),
        "job_gateway_routes",
        ["deployment_alias"],
    )
    op.create_check_constraint(
        op.f("ck_job_gateway_routes_funding_route_coherent"),
        "job_gateway_routes",
        "(funding_route = 'platform' AND credential_id IS NULL AND provider IS NULL "
        "AND upstream_model IS NULL AND deployment_alias IS NULL "
        "AND input_cost_per_token IS NULL AND output_cost_per_token IS NULL "
        "AND cache_read_input_token_cost IS NULL "
        "AND cache_creation_input_token_cost IS NULL "
        "AND catalog_endpoint IS NULL AND catalog_observed_at IS NULL) OR "
        "(funding_route = 'byo_api_key' AND credential_id IS NOT NULL "
        "AND provider::text = 'cheaperinference' AND upstream_model IS NOT NULL "
        "AND deployment_alias IS NOT NULL AND input_cost_per_token IS NOT NULL "
        "AND input_cost_per_token >= 0 AND output_cost_per_token IS NOT NULL "
        "AND output_cost_per_token >= 0 "
        "AND (cache_read_input_token_cost IS NULL "
        "OR cache_read_input_token_cost >= 0) "
        "AND (cache_creation_input_token_cost IS NULL "
        "OR cache_creation_input_token_cost >= 0) "
        "AND catalog_endpoint IS NOT NULL "
        "AND catalog_observed_at IS NOT NULL)",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("ck_job_gateway_routes_funding_route_coherent"),
        "job_gateway_routes",
        type_="check",
    )
    op.drop_constraint(
        op.f("uq_job_gateway_routes_deployment_alias"),
        "job_gateway_routes",
        type_="unique",
    )
    op.drop_constraint(
        op.f("fk_job_gateway_routes_credential_id_user_credentials"),
        "job_gateway_routes",
        type_="foreignkey",
    )
    for column in (
        "catalog_observed_at",
        "catalog_endpoint",
        "cache_creation_input_token_cost",
        "cache_read_input_token_cost",
        "output_cost_per_token",
        "input_cost_per_token",
        "deployment_alias",
        "upstream_model",
        "provider",
        "credential_id",
        "funding_route",
    ):
        op.drop_column("job_gateway_routes", column)
