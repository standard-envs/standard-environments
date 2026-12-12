"""Support CLI API proxies and optional BYOK model rates."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "852a1b2c3d4e"
down_revision = "f2aa6338ae87"
branch_labels = None
depends_on = None

_CONSTRAINT = "ck_job_gateway_routes_funding_route_coherent"
_WITH_PROXY = (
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
_BEFORE_PROXY = (
    "(funding_route = 'platform' AND credential_id IS NULL AND provider IS NULL"
    " AND upstream_model IS NULL AND (deployment_alias IS NULL OR "
    "deployment_alias ~ '^sh-[0-9a-f]{8}-[a-z0-9][a-z0-9.-]{0,60}$') AND "
    "input_cost_per_token IS NULL AND output_cost_per_token IS NULL AND "
    "cache_read_input_token_cost IS NULL AND cache_creation_input_token_cost IS"
    " NULL AND request_cost IS NULL AND catalog_endpoint IS NULL AND "
    "catalog_observed_at IS NULL) OR (funding_route = 'byo_api_key' AND "
    "credential_id IS NOT NULL AND provider::text IN ('anthropic', "
    "'cheaperinference', 'deepseek', 'openai', 'openrouter') AND upstream_model"
    " IS NOT NULL AND deployment_alias IS NOT NULL AND input_cost_per_token IS "
    "NOT NULL AND input_cost_per_token >= 0 AND output_cost_per_token IS NOT "
    "NULL AND output_cost_per_token >= 0 AND (cache_read_input_token_cost IS "
    "NULL OR cache_read_input_token_cost >= 0) AND "
    "(cache_creation_input_token_cost IS NULL OR "
    "cache_creation_input_token_cost >= 0) AND (request_cost IS NULL OR "
    "request_cost >= 0) AND catalog_endpoint IS NOT NULL AND "
    "catalog_observed_at IS NOT NULL)"
)


def _rates(nullable: bool, condition: str) -> None:
    """Keep the credential and destination mandatory even without a quote."""
    for table in ("gateway_login_models", "plugin_run_gateway_routes"):
        for column in ("input_cost_per_token", "output_cost_per_token"):
            op.alter_column(table, column, nullable=nullable)
    for column in ("input_usd_per_token", "output_usd_per_token", "price_observed_at"):
        op.alter_column("job_model_targets", column, nullable=nullable)
    op.drop_constraint(op.f(_CONSTRAINT), "job_gateway_routes", type_="check")
    op.create_check_constraint(op.f(_CONSTRAINT), "job_gateway_routes", condition)


def upgrade() -> None:
    """Add the per-login proxy catalog and allow missing model rates."""
    op.execute("ALTER TYPE credential_kind ADD VALUE IF NOT EXISTS 'api_proxy'")
    op.add_column("user_credentials", sa.Column("proxy_url", sa.Text()))
    op.add_column("user_credentials", sa.Column("proxy_models", postgresql.JSONB()))
    op.add_column(
        "user_credentials", sa.Column("proxy_listed_at", sa.DateTime(timezone=True))
    )
    op.execute("""
        CREATE FUNCTION proxy_listing_changed() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM agent_verdict_mark(NEW.user_id);
            PERFORM pg_notify('ge_live_changes', 'listings:' || NEW.user_id);
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER proxy_listing_refresh AFTER UPDATE ON user_credentials
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        WHEN (OLD.proxy_listed_at IS DISTINCT FROM NEW.proxy_listed_at)
        EXECUTE FUNCTION proxy_listing_changed()
    """)
    _rates(True, _WITH_PROXY)
    op.create_check_constraint(
        op.f("ck_job_model_targets_price_complete"),
        "job_model_targets",
        "(input_usd_per_token IS NULL AND output_usd_per_token IS NULL "
        "AND price_observed_at IS NULL) OR (input_usd_per_token IS NOT NULL "
        "AND output_usd_per_token IS NOT NULL AND price_observed_at IS NOT NULL)",
    )


def downgrade() -> None:
    """Retire proxy and unpriced routes first. Keep the PostgreSQL enum value."""
    # bounded: read-only EXISTS probes stop at the first incompatible row.
    op.execute(f"""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM user_credentials WHERE kind::text = 'api_proxy')
            OR EXISTS (SELECT FROM job_gateway_routes WHERE NOT ({_BEFORE_PROXY}))
            OR EXISTS (SELECT FROM job_model_targets WHERE price_observed_at IS NULL)
            OR EXISTS (SELECT FROM gateway_login_models
                       WHERE input_cost_per_token IS NULL
                          OR output_cost_per_token IS NULL)
            OR EXISTS (SELECT FROM plugin_run_gateway_routes
                       WHERE input_cost_per_token IS NULL
                          OR output_cost_per_token IS NULL)
            THEN
                RAISE EXCEPTION
                    'cannot downgrade with proxy credentials or incompatible routes';
            END IF;
        END $$
    """)
    op.drop_constraint(
        op.f("ck_job_model_targets_price_complete"), "job_model_targets", type_="check"
    )
    _rates(False, _BEFORE_PROXY)
    op.execute("DROP TRIGGER proxy_listing_refresh ON user_credentials")
    op.execute("DROP FUNCTION proxy_listing_changed()")
    for column in ("proxy_listed_at", "proxy_models", "proxy_url"):
        op.drop_column("user_credentials", column)
