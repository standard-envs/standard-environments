from __future__ import annotations

import pytest

from ge_cli_core.models.platform_gateway_providers import (
    PLATFORM_GATEWAY_PROVIDERS,
    gateway_provider_for_model,
    is_platform_gateway_model,
    normalize_platform_gateway_model,
)


def test_platform_provider_registry_owns_route_and_secret_facts() -> None:
    cheaper = PLATFORM_GATEWAY_PROVIDERS["cheaperinference"]

    assert cheaper.api_base == "https://api.cheaperinference.com/v1"
    assert cheaper.api_key_env == "CI_API_KEY"
    assert cheaper.catalog_path == "/models"
    assert cheaper.upstream_model_prefix == "openai"


def test_qualified_cheaperinference_model_round_trips() -> None:
    model = "cheaperinference/gpt-5.4-mini"

    assert is_platform_gateway_model(model)
    assert gateway_provider_for_model(model).id == "cheaperinference"
    assert normalize_platform_gateway_model(model) == model


def test_qualified_cheaperinference_namespaced_model_round_trips() -> None:
    model = "cheaperinference/google/gemini-3.5-flash-lite"

    assert is_platform_gateway_model(model)
    assert normalize_platform_gateway_model(model) == model


def test_unqualified_models_remain_backward_compatible_openrouter_routes() -> None:
    assert normalize_platform_gateway_model("openai/gpt-4.1") == (
        "openrouter/openai/gpt-4.1"
    )


@pytest.mark.parametrize(
    "model",
    (
        "",
        "cheaperinference/",
        "cheaperinference/has space",
        "cheaperinference/foo//bar",
        "cheaperinference/Foo",
        "cheaperinference/sk-secret",
        "cheaperinference/one/two/three",
        "openrouter/foo//bar",
        "openrouter/OpenAI/gpt-4.1",
        "openrouter/openai/sk-secret",
        "unknown/model",
    ),
)
def test_platform_model_validation_fails_closed(model: str) -> None:
    assert not is_platform_gateway_model(model)
    if model.partition("/")[0] in PLATFORM_GATEWAY_PROVIDERS:
        with pytest.raises(ValueError):
            normalize_platform_gateway_model(model)


def test_a_vendor_namespace_openrouter_shares_keeps_its_openrouter_route() -> None:
    """460 review: OpenRouter lists `deepseek/...` too, and launch targets are
    bare ids, so the platform route keeps the pre-460 meaning; the DeepSeek row
    is still the provider a user's own key routes through."""
    assert normalize_platform_gateway_model("deepseek/deepseek-chat") == (
        "openrouter/deepseek/deepseek-chat"
    )
    assert is_platform_gateway_model("deepseek/deepseek-flash")
    assert gateway_provider_for_model("deepseek/deepseek-flash").id == "deepseek"
    assert not PLATFORM_GATEWAY_PROVIDERS["cheaperinference"].shared_with_openrouter


@pytest.mark.parametrize(
    ("model", "marked", "vendor"),
    (
        ("openrouter/anthropic/claude-haiku-5.5", True, None),
        ("openrouter/google/gemini-2.5-flash", False, None),
        ("openrouter/openai/gpt-6-luna", False, None),
        ("cheaperinference/claude-haiku-5.5", True, None),
        ("cheaperinference/claude-haiku-4.5", True, "anthropic"),
        ("cheaperinference/qwen3.5-flash", True, None),
        ("cheaperinference/qwen3.7-flash", True, None),
        ("cheaperinference/qwen3-coder-30b-a3b", False, "Alibaba"),
        ("cheaperinference/gemini-3-flash", False, None),
        ("cheaperinference/deepseek-v4.1-flash", False, None),
        ("deepseek/deepseek-chat", False, None),
    ),
)
def test_only_models_whose_upstream_needs_markers_get_cache_points(
    model: str, marked: bool, vendor: str | None
) -> None:
    """Claude is marked from its upstream row. OpenRouter Google is not marked
    here: this call passes no write price, and a last-message marker costs more."""
    provider_id, _, provider_model_id = model.partition("/")
    points = PLATFORM_GATEWAY_PROVIDERS[provider_id].cache_control_points(
        provider_model_id, vendor=vendor
    )

    if marked:
        assert points == [
            {"location": "message", "role": "system"},
            {"location": "message", "index": -1},
        ]
    else:
        assert points is None
