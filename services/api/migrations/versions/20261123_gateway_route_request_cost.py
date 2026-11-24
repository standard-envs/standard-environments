"""Store an own-key gateway route's per-request fee beside its token rates."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c3e8a1b74f26"
down_revision: str | Sequence[str] | None = "f6b967361a4f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONSTRAINT = "ck_job_gateway_routes_funding_route_coherent"

# Pasted from ge_api.db.gateway_routes_sql.render_funding_route_check().
_WITH_REQUEST_COST = (
    "(funding_route = 'platform' AND credential_id IS NULL AND "
    "provider IS NULL AND upstream_model IS NULL AND "
    "(deployment_alias IS NULL OR "
    "deployment_alias ~ '^sh-[0-9a-f]{8}-[a-z0-9][a-z0-9.-]{0,60}$') "
    "AND input_cost_per_token IS NULL AND "
    "output_cost_per_token IS NULL AND cache_read_input_token_cost IS NULL "
    "AND cache_creation_input_token_cost IS NULL AND request_cost IS NULL "
    "AND catalog_endpoint IS NULL AND "
    "catalog_observed_at IS NULL) OR "
    "(funding_route = 'byo_api_key' AND credential_id IS NOT NULL AND "
    "provider::text IN ('anthropic', 'cheaperinference', 'deepseek', 'openai', "
    "'openrouter') AND upstream_model IS NOT NULL "
    "AND deployment_alias IS NOT NULL AND input_cost_per_token IS NOT NULL "
    "AND input_cost_per_token >= 0 AND output_cost_per_token IS NOT NULL "
    "AND output_cost_per_token >= 0 "
    "AND (cache_read_input_token_cost IS NULL "
    "OR cache_read_input_token_cost >= 0) "
    "AND (cache_creation_input_token_cost IS NULL "
    "OR cache_creation_input_token_cost >= 0) "
    "AND (request_cost IS NULL OR request_cost >= 0) "
    "AND catalog_endpoint IS NOT NULL AND "
    "catalog_observed_at IS NOT NULL)"
)
_WITHOUT_REQUEST_COST = (
    "(funding_route = 'platform' AND credential_id IS NULL AND "
    "provider IS NULL AND upstream_model IS NULL AND "
    "(deployment_alias IS NULL OR "
    "deployment_alias ~ '^sh-[0-9a-f]{8}-[a-z0-9][a-z0-9.-]{0,60}$') "
    "AND input_cost_per_token IS NULL AND "
    "output_cost_per_token IS NULL AND cache_read_input_token_cost IS NULL "
    "AND cache_creation_input_token_cost IS NULL "
    "AND catalog_endpoint IS NULL AND "
    "catalog_observed_at IS NULL) OR "
    "(funding_route = 'byo_api_key' AND credential_id IS NOT NULL AND "
    "provider::text IN ('anthropic', 'cheaperinference', 'deepseek', 'openai', "
    "'openrouter') AND upstream_model IS NOT NULL "
    "AND deployment_alias IS NOT NULL AND input_cost_per_token IS NOT NULL "
    "AND input_cost_per_token >= 0 AND output_cost_per_token IS NOT NULL "
    "AND output_cost_per_token >= 0 "
    "AND (cache_read_input_token_cost IS NULL "
    "OR cache_read_input_token_cost >= 0) "
    "AND (cache_creation_input_token_cost IS NULL "
    "OR cache_creation_input_token_cost >= 0) "
    "AND catalog_endpoint IS NOT NULL AND "
    "catalog_observed_at IS NOT NULL)"
)


def upgrade() -> None:
    """Add the fee column, then require a platform route to leave it empty."""
    op.add_column(
        "job_gateway_routes",
        sa.Column("request_cost", sa.Float(), nullable=True),
    )
    op.drop_constraint(op.f(_CONSTRAINT), "job_gateway_routes", type_="check")
    op.create_check_constraint(
        op.f(_CONSTRAINT), "job_gateway_routes", _WITH_REQUEST_COST
    )


def downgrade() -> None:
    """Restore the token-only CHECK, then drop the fee column."""
    op.drop_constraint(op.f(_CONSTRAINT), "job_gateway_routes", type_="check")
    op.drop_column("job_gateway_routes", "request_cost")
    op.create_check_constraint(
        op.f(_CONSTRAINT), "job_gateway_routes", _WITHOUT_REQUEST_COST
    )
