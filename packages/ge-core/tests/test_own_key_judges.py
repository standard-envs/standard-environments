"""A judge on a saved API key: one route namespace, resolved from the provider rows."""

from __future__ import annotations

import pytest

from ge_cli_core.models.job_env import (
    ROUTED_JUDGE_PREFIXES,
    is_approved_job_env_selector,
    judge_provider_for_selector,
    refused_job_env_selector_names,
)
from ge_cli_core.models.model_providers import (
    MODEL_PROVIDERS,
    ModelSurface,
    own_key_judge_model,
    own_key_judge_row,
)
from ge_core.gcp_batch.manifest import SecretPayload
from ge_core.ports.gateway_route import GatewayRuntime

#: One real model per key the vault holds in production (2026-11-09).
ROUTES = [
    ("anthropic", "claude-opus-5-5"),
    ("openai", "gpt-6-luna"),
    ("deepseek", "deepseek-flash"),
    ("openrouter", "anthropic/claude-opus-5-5"),
    ("cheaperinference", "glm-5.3-flash"),
    ("gradiated", "Qwen/Qwen3.8-27B"),
]


@pytest.mark.parametrize(("provider_id", "model"), ROUTES)
def test_every_gateway_provider_judges_on_a_saved_key(
    provider_id: str, model: str
) -> None:
    """Each upstream's own-key route is an approved selector resolving to its row."""
    selector = f"openai/byok/{provider_id}/{model}"

    assert is_approved_job_env_selector("REWARDKIT_JUDGE", selector)
    assert not refused_job_env_selector_names({"REWARDKIT_JUDGE": selector})
    row = judge_provider_for_selector(selector)
    assert row is not None and row.id == provider_id
    assert own_key_judge_model(selector) == model
    assert f"openai/byok/{provider_id}" in ROUTED_JUDGE_PREFIXES


def test_a_saved_cheaperinference_key_is_not_the_platform_route() -> None:
    """CheaperInference's own-key route is not its platform-billed route."""
    own_key = judge_provider_for_selector("openai/byok/cheaperinference/glm-5.3-flash")
    platform = judge_provider_for_selector("openai/cheaperinference/glm-5.3-flash")

    assert own_key is not None and not own_key.judge_via_platform_gateway
    assert platform is MODEL_PROVIDERS["cheaperinference"]
    assert platform.judge_via_platform_gateway


def test_the_routes_sharing_the_openai_prefix_stay_apart() -> None:
    """Self-hosted, platform and typed OpenRouter routes never read as own-key."""
    assert (
        judge_provider_for_selector("openai/sh-deadbeef-qwen2.5-coder")
        is MODEL_PROVIDERS["self-hosted"]
    )
    assert own_key_judge_row("openai/sh-deadbeef-qwen2.5-coder") is None
    assert own_key_judge_row("openai/cheaperinference/glm-5.3-flash") is None
    assert own_key_judge_row("openrouter/anthropic/claude-opus-5-5") is None


@pytest.mark.parametrize(
    "selector",
    [
        "openai/byok/google/gemini-3.1-pro",
        "openai/byok/nobody/model",
        "openai/byok/openai/sk-leaked-key",
        "openai/byok/anthropic",
    ],
)
def test_a_route_the_gateway_cannot_serve_is_refused(selector: str) -> None:
    """An own-key route for a provider with no upstream row, or no model, is refused."""
    assert not is_approved_job_env_selector("REWARDKIT_JUDGE", selector)
    assert judge_provider_for_selector(selector) is None


def test_every_row_the_gateway_can_call_is_offered_as_a_judge() -> None:
    """Every row with an own-key prefix serves the judge surface."""
    callable_rows = [
        row for row in MODEL_PROVIDERS.values() if row.own_key_judge_prefix is not None
    ]

    assert {row.id for row in callable_rows} == {pid for pid, _ in ROUTES}
    assert all(row.serves(ModelSurface.JUDGE) for row in callable_rows)


def test_the_judge_key_travels_in_the_private_payload_only() -> None:
    """The judge's gateway key round-trips in the secret payload, never its repr."""
    payload = SecretPayload(
        judge_gateway_runtime=GatewayRuntime(
            key="sk-judge-0123456789abcdefghijklmnop", base_url="https://gw.example"
        )
    )

    assert "sk-judge" not in repr(payload)
    restored = SecretPayload.model_validate_json(payload.model_dump_json())
    assert restored.judge_gateway_runtime == payload.judge_gateway_runtime


def test_a_run_whose_only_key_is_its_judges_stays_attributed() -> None:
    """The judge's saved key is off the spec, so the gateway key speaks for it."""
    from uuid import uuid4

    from ge_core.models.market import CredentialSource
    from ge_core.ports.runner import JobSpec

    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={},
        judge_gateway_runtime=GatewayRuntime(
            key="sk-judge-0123456789abcdefghijklmnop", base_url="https://gw.example"
        ),
    )

    assert spec.credential_source is CredentialSource.BYO_API_KEY
