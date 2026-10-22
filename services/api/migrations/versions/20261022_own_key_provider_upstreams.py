"""An own-key gateway route may name any provider with an upstream row, not only the
gateway-only ones. Revision ID: f3b8d61c0a47. Revises: e7a1c93b5d20."""

from collections.abc import Sequence

from alembic import op

revision: str = "f3b8d61c0a47"
down_revision: str | Sequence[str] | None = "e7a1c93b5d20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONSTRAINT = "ck_job_gateway_routes_funding_route_coherent"

_ENTRY_SHAPE = "^sh-[0-9a-f]{8}-[a-z0-9][a-z0-9.-]{0,60}$"


def _funding_route_check(providers: str) -> str:
    """The funding CHECK naming `providers` as the own-key route's providers; pasted
    from ge_api.db.gateway_routes_sql.render_funding_route_check()."""
    return (
        "(funding_route = 'platform' AND credential_id IS NULL AND "
        "provider IS NULL AND upstream_model IS NULL AND "
        "(deployment_alias IS NULL OR "
        f"deployment_alias ~ '{_ENTRY_SHAPE}') "
        "AND input_cost_per_token IS NULL AND "
        "output_cost_per_token IS NULL AND cache_read_input_token_cost IS NULL "
        "AND cache_creation_input_token_cost IS NULL "
        "AND catalog_endpoint IS NULL AND "
        "catalog_observed_at IS NULL) OR "
        "(funding_route = 'byo_api_key' AND credential_id IS NOT NULL AND "
        f"provider::text IN ({providers}) AND upstream_model IS NOT NULL "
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


_EVERY_UPSTREAM = _funding_route_check(
    "'anthropic', 'cheaperinference', 'deepseek', 'openai', 'openrouter'"
)
_GATEWAY_ONLY = _funding_route_check("'cheaperinference', 'deepseek'")


def upgrade() -> None:
    """Let an own-key route name every provider the gateway has an upstream for."""
    op.drop_constraint(op.f(_CONSTRAINT), "job_gateway_routes", type_="check")
    op.create_check_constraint(op.f(_CONSTRAINT), "job_gateway_routes", _EVERY_UPSTREAM)


def downgrade() -> None:
    """Restore the gateway-only CHECK; refused while an own-key route names a provider
    outside it, since the code before this revision cannot serve that route."""
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM job_gateway_routes
            WHERE funding_route = 'byo_api_key'
              AND provider::text NOT IN ('cheaperinference', 'deepseek')
          ) THEN
            RAISE EXCEPTION 'own-key routes name newer providers; cannot downgrade';
          END IF;
        END $$;
        """
    )
    op.drop_constraint(op.f(_CONSTRAINT), "job_gateway_routes", type_="check")
    op.create_check_constraint(op.f(_CONSTRAINT), "job_gateway_routes", _GATEWAY_ONLY)
