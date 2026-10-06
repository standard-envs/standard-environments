"""A self-hosted route names its gateway entry apart from the model, and freezes
the model's context window. Revision ID: d52e8fa3c171. Revises: c41d7e9a2b60."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d52e8fa3c171"
down_revision: str | Sequence[str] | None = "c41d7e9a2b60"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONSTRAINT = "ck_job_gateway_routes_funding_route_coherent"

_ENTRY_SHAPE = "^sh-[0-9a-f]{8}-[a-z0-9][a-z0-9.-]{0,60}$"


def _funding_route_check(platform_entry: str) -> str:
    """The funding CHECK with `platform_entry` as the platform branch's entry clause;
    pasted from ge_api.db.gateway_routes_sql.render_funding_route_check()."""
    return (
        "(funding_route = 'platform' AND credential_id IS NULL AND "
        "provider IS NULL AND upstream_model IS NULL AND "
        f"{platform_entry} "
        "AND input_cost_per_token IS NULL AND "
        "output_cost_per_token IS NULL AND cache_read_input_token_cost IS NULL "
        "AND cache_creation_input_token_cost IS NULL "
        "AND catalog_endpoint IS NULL AND "
        "catalog_observed_at IS NULL) OR "
        "(funding_route = 'byo_api_key' AND credential_id IS NOT NULL AND "
        "provider::text IN ('cheaperinference', 'deepseek') "
        "AND upstream_model IS NOT NULL "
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


_ENTRY_ALLOWED = _funding_route_check(
    f"(deployment_alias IS NULL OR deployment_alias ~ '{_ENTRY_SHAPE}')"
)
_ENTRY_REFUSED = _funding_route_check("deployment_alias IS NULL")


def upgrade() -> None:
    """Add the column and let a platform route name a self-hosted entry."""
    op.add_column(
        "job_gateway_routes",
        sa.Column("model_context_length", sa.Integer(), nullable=True),
    )
    op.drop_constraint(op.f(_CONSTRAINT), "job_gateway_routes", type_="check")
    op.create_check_constraint(op.f(_CONSTRAINT), "job_gateway_routes", _ENTRY_ALLOWED)


def downgrade() -> None:
    """Restore the entry-free platform CHECK; refused while a platform route names
    an entry, since the code before this revision cannot serve that route."""
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM job_gateway_routes
            WHERE funding_route = 'platform' AND deployment_alias IS NOT NULL
          ) THEN
            RAISE EXCEPTION 'self-hosted routes name a gateway entry; cannot downgrade';
          END IF;
        END $$;
        """
    )
    op.drop_constraint(op.f(_CONSTRAINT), "job_gateway_routes", type_="check")
    op.create_check_constraint(op.f(_CONSTRAINT), "job_gateway_routes", _ENTRY_REFUSED)
    op.drop_column("job_gateway_routes", "model_context_length")
