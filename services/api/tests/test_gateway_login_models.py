"""Own-key login entries take markers from the upstream rule."""

from __future__ import annotations

from uuid import uuid4

import pytest

from ge_api.db.tables import JobGatewayRoute
from ge_api.services.gateway_login_models import _cache_markers, _drop_params
from ge_core.models.credential import CredentialProvider


def _route(provider: CredentialProvider, model: str) -> JobGatewayRoute:
    """An unsaved own-key route with the fields the marker check reads."""
    return JobGatewayRoute(
        job_id=uuid4(),
        gateway_id="gateway.test",
        key_alias=f"alias-{uuid4()}",
        model=model,
        secret_ref=f"secret://{uuid4()}",
        provider=provider,
    )


def test_gateway_login_cache_markers_unchanged_for_anthropic_and_openai_routes() -> (
    None
):
    """Anthropic and CheaperInference Claude stay marked; OpenAI does not.
    Own-key CheaperInference passes no vendor, so the model id still matches."""
    assert _cache_markers(
        _route(CredentialProvider.ANTHROPIC, "anthropic/claude-haiku-5-5")
    )
    assert not _cache_markers(_route(CredentialProvider.OPENAI, "openai/gpt-5.4-mini"))
    assert _cache_markers(
        _route(CredentialProvider.CHEAPERINFERENCE, "cheaperinference/claude-haiku-5.5")
    )
    assert not _cache_markers(
        _route(CredentialProvider.CHEAPERINFERENCE, "cheaperinference/gpt-4.1-nano")
    )


def test_own_key_openrouter_passes_its_stored_write_price() -> None:
    """A priced OpenRouter own-key route is marked; an unpriced one is not."""
    model = "openrouter/qwen/qwen3.7-flash"
    priced = _route(CredentialProvider.OPENROUTER, model)
    priced.cache_creation_input_token_cost = 0.0000001

    assert _cache_markers(priced)
    assert not _cache_markers(_route(CredentialProvider.OPENROUTER, model))


def test_priced_openrouter_google_registers_the_system_point_only() -> None:
    """A priced Gemini own-key entry marks the system message, not the last one."""
    from pydantic import SecretStr

    from ge_api.services.gateway_login_models import _login_registration
    from ge_core.adapters.litellm_proxy import ByokModelRegistration

    route = _route(CredentialProvider.OPENROUTER, "openrouter/google/gemini-3.7-flash")
    route.deployment_alias = "ge-login-gemini"
    route.upstream_model = "google/gemini-3.7-flash"
    route.input_cost_per_token = 0.00000075
    route.output_cost_per_token = 0.00000375
    route.cache_creation_input_token_cost = 0.0000001
    registration = _login_registration(
        route, api_base="https://openrouter.ai/api/v1", api_key=SecretStr("key")
    )
    payload = ByokModelRegistration(
        alias=registration.alias,
        upstream_model=registration.upstream_model,
        api_base=registration.api_base,
        api_key=registration.api_key,
        input_cost_per_token=registration.input_cost_per_token,
        output_cost_per_token=registration.output_cost_per_token,
        cache_markers=registration.cache_markers,
        cache_control_injection_points=(
            None
            if registration.cache_control_injection_points is None
            else [dict(point) for point in registration.cache_control_injection_points]
        ),
    ).payload()

    assert payload["litellm_params"]["cache_control_injection_points"] == [
        {"location": "message", "role": "system"}
    ]


def test_a_login_entry_registers_the_route_request_fee() -> None:
    """The gateway entry carries the route's request fee beside its token rates."""
    from pydantic import SecretStr

    from ge_api.services.gateway_login_models import _login_registration
    from ge_core.adapters.litellm_proxy import ByokModelRegistration

    route = _route(CredentialProvider.OPENROUTER, "openrouter/openai/gpt-4.1")
    route.deployment_alias = "ge-login-gpt"
    route.upstream_model = "openai/gpt-4.1"
    route.input_cost_per_token = 0.000002
    route.output_cost_per_token = 0.000008
    route.request_cost = 5
    registration = _login_registration(
        route, api_base="https://openrouter.ai/api/v1", api_key=SecretStr("key")
    )
    payload = ByokModelRegistration(
        alias=registration.alias,
        upstream_model=registration.upstream_model,
        api_base=registration.api_base,
        api_key=registration.api_key,
        input_cost_per_token=registration.input_cost_per_token,
        output_cost_per_token=registration.output_cost_per_token,
        input_cost_per_request=registration.input_cost_per_request,
    ).payload()

    assert payload["litellm_params"]["input_cost_per_request"] == pytest.approx(5)


def test_only_deepseek_entries_drop_the_response_format() -> None:
    """DeepSeek refuses any `json_schema` format (probe 2026-11-09); no one else."""
    assert _drop_params(
        _route(CredentialProvider.DEEPSEEK, "deepseek/deepseek-flash")
    ) == ["response_format"]
    for provider, model in (
        (CredentialProvider.ANTHROPIC, "anthropic/claude-haiku-5-5"),
        (CredentialProvider.OPENAI, "openai/gpt-5.4-mini"),
        (CredentialProvider.OPENROUTER, "openrouter/qwen/qwen3.7-flash"),
        (CredentialProvider.CHEAPERINFERENCE, "cheaperinference/gpt-4.1-nano"),
    ):
        assert _drop_params(_route(provider, model)) is None


@pytest.mark.parametrize("connection_bound", [True, False])
async def test_clearing_a_rate_invalidates_the_held_alias_before_delete(
    monkeypatch, connection_bound
):
    """A failed gateway rewrite cannot leave a committed record of the deleted alias."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from pydantic import SecretStr
    from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

    from ge_api.services import gateway_login_models as entries

    route = _route(CredentialProvider.OPENAI, "openai/gpt-5")
    route.credential_id = uuid4()
    route.credential_secret_ref = "ref"
    route.deployment_alias = "login"
    route.upstream_model = route.model
    wanted = entries._wanted(route, api_base="https://api.test", secret_ref="ref")
    row = SimpleNamespace(**wanted, removed_at=None)
    row.input_cost_per_token = 0.1
    row.output_cost_per_token = 0.2
    session = AsyncMock()
    session.get.return_value = row
    lifecycle = AsyncMock()
    lifecycle.register_login_model.side_effect = RuntimeError("gateway failure")
    independent = MagicMock()
    engine = create_async_engine("postgresql+asyncpg://")
    session.bind = engine.connect() if connection_bound else engine
    monkeypatch.setattr(AsyncEngine, "begin", lambda self: independent)
    client = independent.__aenter__.return_value
    order = []

    async def invalidate(statement):
        """Check the committed invalidation affects only the retiring entry."""
        assert "removed_at" in str(statement)
        assert "login" in statement.compile().params.values()
        order.append("invalidate")

    client.execute.side_effect = invalidate
    lifecycle.forget_login_model.side_effect = lambda alias: order.append("delete")
    with pytest.raises(RuntimeError, match="gateway failure"):
        await entries.ensure_login_model(
            session,
            lifecycle,
            route=route,
            api_base="https://api.test",
            api_key=SecretStr("key"),
        )
    assert order == ["invalidate", "delete"]
    independent.__aexit__.assert_awaited_once_with(None, None, None)
    session.commit.assert_not_awaited()
