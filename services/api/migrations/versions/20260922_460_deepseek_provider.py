"""460: a DeepSeek key is a credential, and its route passes the funding CHECK.

Revision ID: 460a1b2c3d4e
Revises: 462a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "460a1b2c3d4e"
down_revision: str | None = "462a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONSTRAINT = "ck_job_gateway_routes_funding_route_coherent"


def _funding_route_check(byok_providers: str) -> str:
    # Pasted from ge_api.db.gateway_routes_sql.render_funding_route_check().
    return (
        "(funding_route = 'platform' AND credential_id IS NULL AND "
        "provider IS NULL AND upstream_model IS NULL AND "
        "deployment_alias IS NULL AND input_cost_per_token IS NULL AND "
        "output_cost_per_token IS NULL AND cache_read_input_token_cost IS NULL "
        "AND cache_creation_input_token_cost IS NULL "
        "AND catalog_endpoint IS NULL AND "
        "catalog_observed_at IS NULL) OR "
        "(funding_route = 'byo_api_key' AND credential_id IS NOT NULL AND "
        f"{byok_providers} AND upstream_model IS NOT NULL "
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
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE credential_provider ADD VALUE IF NOT EXISTS 'deepseek'")
    op.drop_constraint(op.f(_CONSTRAINT), "job_gateway_routes", type_="check")
    op.create_check_constraint(
        op.f(_CONSTRAINT),
        "job_gateway_routes",
        _funding_route_check("provider::text IN ('cheaperinference', 'deepseek')"),
    )


def downgrade() -> None:
    """Restores the CheaperInference-only CHECK; refused while DeepSeek credentials
    or routes exist, and 'deepseek' stays a label (no DROP VALUE), as 118 did."""
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM user_credentials WHERE provider::text = 'deepseek'
          ) THEN
            RAISE EXCEPTION 'cannot downgrade: DeepSeek credentials exist';
          END IF;
        END $$
        """
    )
    op.drop_constraint(op.f(_CONSTRAINT), "job_gateway_routes", type_="check")
    op.create_check_constraint(
        op.f(_CONSTRAINT),
        "job_gateway_routes",
        _funding_route_check("provider::text = 'cheaperinference'"),
    )
