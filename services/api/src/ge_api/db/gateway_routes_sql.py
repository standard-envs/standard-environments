"""SQL for the gateway route funding CHECK, rendered from the provider table; a
migration pastes the literal and ``test_migrations.py`` goes red on drift (460)."""

from __future__ import annotations

from collections.abc import Iterable

from ge_cli_core.models.model_providers import (
    PROXY_PROVIDERS,
    ModelProvider,
    own_key_gateway_providers,
)
from ge_cli_core.models.model_shapes import SELF_HOSTED_ALIAS_PATTERN

__all__ = ["render_funding_route_check"]


def render_funding_route_check(providers: Iterable[ModelProvider] | None = None) -> str:
    """The ``job_gateway_routes`` funding CHECK: a platform route names no user facts
    but a self-hosted entry; a user-funded one names every own-key route fact."""
    names = ", ".join(
        f"'{provider.value}'"
        for provider in sorted(
            own_key_gateway_providers(providers) | PROXY_PROVIDERS.keys()
        )
    )
    return (
        "(funding_route = 'platform' AND credential_id IS NULL AND "
        "provider IS NULL AND upstream_model IS NULL AND "
        "(deployment_alias IS NULL OR "
        f"deployment_alias ~ '{SELF_HOSTED_ALIAS_PATTERN}') "
        "AND input_cost_per_token IS NULL AND "
        "output_cost_per_token IS NULL AND cache_read_input_token_cost IS NULL "
        "AND cache_creation_input_token_cost IS NULL AND request_cost IS NULL "
        "AND catalog_endpoint IS NULL AND "
        "catalog_observed_at IS NULL) OR "
        "(funding_route = 'byo_api_key' AND credential_id IS NOT NULL AND "
        f"provider::text IN ({names}) AND upstream_model IS NOT NULL "
        "AND deployment_alias IS NOT NULL AND "
        "((input_cost_per_token IS NULL AND output_cost_per_token IS NULL) OR "
        "(input_cost_per_token IS NOT NULL AND input_cost_per_token >= 0 "
        "AND output_cost_per_token IS NOT NULL AND output_cost_per_token >= 0)) "
        "AND (cache_read_input_token_cost IS NULL "
        "OR cache_read_input_token_cost >= 0) "
        "AND (cache_creation_input_token_cost IS NULL "
        "OR cache_creation_input_token_cost >= 0) "
        "AND (request_cost IS NULL OR request_cost >= 0) "
        "AND catalog_endpoint IS NOT NULL AND "
        "catalog_observed_at IS NOT NULL)"
    )
