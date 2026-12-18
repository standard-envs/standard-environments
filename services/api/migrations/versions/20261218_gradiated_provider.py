"""Persist Gradiated as a credential provider, and let its own-key route pass the
funding CHECK. Revision ID: 1082a1b2c3d4. Revises: 879a6b3e4d21."""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "1082a1b2c3d4"
down_revision: str | None = "879a6b3e4d21"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONSTRAINT = "ck_job_gateway_routes_funding_route_coherent"
# Pasted from ge_api.db.gateway_routes_sql.render_funding_route_check().
_WITH_GRADIATED = (
    "(funding_route = 'platform' AND credential_id IS NULL AND provider IS NULL"
    " AND upstream_model IS NULL AND (deployment_alias IS NULL OR "
    "deployment_alias ~ '^sh-[0-9a-f]{8}-[a-z0-9][a-z0-9.-]{0,60}$') AND "
    "input_cost_per_token IS NULL AND output_cost_per_token IS NULL AND "
    "cache_read_input_token_cost IS NULL AND cache_creation_input_token_cost IS"
    " NULL AND request_cost IS NULL AND catalog_endpoint IS NULL AND "
    "catalog_observed_at IS NULL) OR (funding_route = 'byo_api_key' AND "
    "credential_id IS NOT NULL AND provider::text IN ('anthropic', "
    "'antigravity', 'cheaperinference', 'deepseek', 'gradiated', 'openai', "
    "'openrouter', 'xai') AND upstream_model IS NOT NULL AND deployment_alias "
    "IS NOT NULL AND ((input_cost_per_token IS NULL AND output_cost_per_token "
    "IS NULL) OR (input_cost_per_token IS NOT NULL AND input_cost_per_token >= "
    "0 AND output_cost_per_token IS NOT NULL AND output_cost_per_token >= 0)) "
    "AND (cache_read_input_token_cost IS NULL OR cache_read_input_token_cost >="
    " 0) AND (cache_creation_input_token_cost IS NULL OR "
    "cache_creation_input_token_cost >= 0) AND (request_cost IS NULL OR "
    "request_cost >= 0) AND catalog_endpoint IS NOT NULL AND "
    "catalog_observed_at IS NOT NULL)"
)
_BEFORE_GRADIATED = (
    "(funding_route = 'platform' AND credential_id IS NULL AND provider IS NULL"
    " AND upstream_model IS NULL AND (deployment_alias IS NULL OR "
    "deployment_alias ~ '^sh-[0-9a-f]{8}-[a-z0-9][a-z0-9.-]{0,60}$') AND "
    "input_cost_per_token IS NULL AND output_cost_per_token IS NULL AND "
    "cache_read_input_token_cost IS NULL AND cache_creation_input_token_cost IS"
    " NULL AND request_cost IS NULL AND catalog_endpoint IS NULL AND "
    "catalog_observed_at IS NULL) OR (funding_route = 'byo_api_key' AND "
    "credential_id IS NOT NULL AND provider::text IN ('anthropic', "
    "'antigravity', 'cheaperinference', 'deepseek', 'openai', 'openrouter', "
    "'xai') AND upstream_model IS NOT NULL AND deployment_alias IS NOT NULL AND"
    " ((input_cost_per_token IS NULL AND output_cost_per_token IS NULL) OR "
    "(input_cost_per_token IS NOT NULL AND input_cost_per_token >= 0 AND "
    "output_cost_per_token IS NOT NULL AND output_cost_per_token >= 0)) AND "
    "(cache_read_input_token_cost IS NULL OR cache_read_input_token_cost >= 0) "
    "AND (cache_creation_input_token_cost IS NULL OR "
    "cache_creation_input_token_cost >= 0) AND (request_cost IS NULL OR "
    "request_cost >= 0) AND catalog_endpoint IS NOT NULL AND "
    "catalog_observed_at IS NOT NULL)"
)


def _check(condition: str) -> None:
    """Replace the funding CHECK with *condition*."""
    op.drop_constraint(op.f(_CONSTRAINT), "job_gateway_routes", type_="check")
    op.create_check_constraint(op.f(_CONSTRAINT), "job_gateway_routes", condition)


def upgrade() -> None:
    """Add 'gradiated' outside the transaction, so registration can use it at once."""
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE credential_provider ADD VALUE IF NOT EXISTS 'gradiated'")
    _check(_WITH_GRADIATED)


def downgrade() -> None:
    """Refused while Gradiated credentials exist; 'gradiated' stays a label."""
    # bounded: a read-only EXISTS probe that stops at the first Gradiated row.
    # Review (STA-1082): a Gradiated route left without its credential still fails
    # the restored CHECK below, so the downgrade is refused either way.
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM user_credentials WHERE provider::text = 'gradiated'
          ) THEN
            RAISE EXCEPTION 'cannot downgrade: Gradiated credentials exist';
          END IF;
        END $$
        """
    )
    _check(_BEFORE_GRADIATED)
