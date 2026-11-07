"""Own-key login entries take markers from the upstream rule."""

from __future__ import annotations

from uuid import uuid4

from ge_api.db.tables import JobGatewayRoute
from ge_api.services.gateway_login_models import _cache_markers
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
