"""Representative OpenRouter probes across every retained routing class."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from ge_api.adapters.harbor_roster import (
    load_native_agent_definitions,
    routes_openrouter_model,
)
from ge_core.harbor.harness_registry import (
    HarnessRegistryView,
    discover_harness_registry,
)
from ge_core.harbor.provider_support import PINNED_HARNESS_PROVIDER_SUPPORT
from ge_core.models.agent_roster import HarnessRoutingClass, HarnessRoutingMechanism
from ge_core.ports.gateway_route import GatewayProtocol

_LING = "openrouter/inclusionai/ling-3.0-flash-fin:free"
_SOURCE_PROVEN_OPENAI_HANDOFFS = (
    "aider",
    "mini-swe-agent",
    "swe-agent",
    "opencode",
    "mimo",
    "mcode",
    "openhands",
    "qwen-coder",
    "trae-agent",
)
_ROUTING_CLASS_CASES = [
    (
        "goose",
        HarnessRoutingClass.SHARED_ROUTING,
        HarnessRoutingMechanism.RESOLVED_MODEL_CONNECTION,
        False,
        None,
    ),
    (
        "grok-build",
        HarnessRoutingClass.ADAPTER_ROUTING,
        HarnessRoutingMechanism.AGENT_ENV,
        True,
        None,
    ),
    (
        "codex",
        HarnessRoutingClass.SUBSCRIPTION_CLI,
        HarnessRoutingMechanism.EXTERNAL_CLI,
        False,
        None,
    ),
    (
        "nop",
        HarnessRoutingClass.CREDENTIALLESS,
        HarnessRoutingMechanism.CREDENTIALLESS,
        False,
        "credentialless/credentialless",
    ),
    (
        "copilot-cli",
        HarnessRoutingClass.ADAPTER_ROUTING,
        HarnessRoutingMechanism.AGENT_ENV,
        False,
        None,
    ),
    (
        "cursor-cli",
        HarnessRoutingClass.UNPROVEN,
        HarnessRoutingMechanism.UNDETERMINED,
        False,
        "no base-URL seam",
    ),
    (
        "hermes",
        HarnessRoutingClass.ADAPTER_ROUTING,
        HarnessRoutingMechanism.AGENT_ENV,
        True,
        None,
    ),
]


def test_route_probe_matrix_covers_every_routing_class() -> None:
    assert {case[1] for case in _ROUTING_CLASS_CASES} == set(HarnessRoutingClass)


@pytest.mark.parametrize(
    ("harness", "routing_class", "mechanism", "source_routes_direct", "error"),
    _ROUTING_CLASS_CASES,
)
def test_each_routing_class_keeps_direct_and_platform_routes_distinct(
    harness: str,
    routing_class: HarnessRoutingClass,
    mechanism: HarnessRoutingMechanism,
    source_routes_direct: bool,
    error: str | None,
) -> None:
    definitions = {item.name: item for item in load_native_agent_definitions()}
    view = HarnessRegistryView.from_snapshot(
        discover_harness_registry(generated_at=datetime.now(UTC))
    )
    row = view.row_for(harness)

    assert (row.classification, row.routing_mechanism) == (routing_class, mechanism)
    assert row.gateway_smoke_proven is False
    assert routes_openrouter_model(definitions[harness], _LING) is source_routes_direct
    if error is not None:
        with pytest.raises(ValueError, match=error):
            view.gateway_smoke_plan(harness, _LING)
        return

    plan = view.gateway_smoke_plan(harness, _LING)
    assert plan.gateway_model == _LING
    assert plan.harbor_model == f"openai/{_LING}"
    assert plan.protocol is GatewayProtocol.OPENAI_COMPATIBLE
    with pytest.raises(ValueError, match="awaiting a retained LiteLLM smoke run"):
        view.platform_litellm_plan((harness,), _LING)


@pytest.mark.parametrize(
    ("harness", "native_provider", "gateway_protocol"),
    [
        ("codex", "openai", GatewayProtocol.OPENAI_COMPATIBLE),
        ("claude-code", "anthropic", GatewayProtocol.ANTHROPIC_COMPATIBLE),
    ],
)
def test_subscription_cli_adapter_seams_do_not_claim_openrouter(
    harness: str, native_provider: str, gateway_protocol: GatewayProtocol
) -> None:
    definitions = {item.name: item for item in load_native_agent_definitions()}
    support = PINNED_HARNESS_PROVIDER_SUPPORT[harness]

    assert support.accepted_providers == frozenset({native_provider})
    assert support.routing_class is HarnessRoutingClass.SUBSCRIPTION_CLI
    assert support.routing_mechanism is HarnessRoutingMechanism.EXTERNAL_CLI
    assert support.gateway_protocol is gateway_protocol
    assert routes_openrouter_model(definitions[harness], _LING) is False


def test_claude_code_keeps_subscription_identity_but_can_prove_gateway_route() -> None:
    view = HarnessRegistryView.from_snapshot(
        discover_harness_registry(generated_at=datetime.now(UTC))
    )
    row = view.row_for("claude-code")

    assert row.classification is HarnessRoutingClass.SUBSCRIPTION_CLI
    assert row.routing_mechanism is HarnessRoutingMechanism.EXTERNAL_CLI
    plan = view.gateway_smoke_plan("claude-code", _LING)
    assert plan.gateway_model == _LING
    assert plan.harbor_model == _LING
    assert plan.protocol is GatewayProtocol.ANTHROPIC_COMPATIBLE


@pytest.mark.parametrize("harness", _SOURCE_PROVEN_OPENAI_HANDOFFS)
def test_source_proven_openai_handoffs_can_enter_the_smoke_workflow(
    harness: str,
) -> None:
    view = HarnessRegistryView.from_snapshot(
        discover_harness_registry(generated_at=datetime.now(UTC))
    )

    plan = view.gateway_smoke_plan(harness, _LING)

    assert plan.gateway_model == _LING
    # Aider strips Harbor's provider segment before its LiteLLM client sees the
    # model, so its channel carries the openai/ prefix twice.
    expected_prefix = "openai/openai" if harness == "aider" else "openai"
    assert plan.harbor_model == f"{expected_prefix}/{_LING}"
    assert plan.protocol is GatewayProtocol.OPENAI_COMPATIBLE
    with pytest.raises(ValueError, match="awaiting a retained LiteLLM smoke run"):
        view.platform_litellm_plan((harness,), _LING)


def test_pi_custom_endpoint_route_carries_its_model_api_kwarg() -> None:
    """Harbor v0.22 Pi refuses a custom endpoint without model_api; the
    channel supplies the one Harbor's own tests pair with OPENAI_BASE_URL."""
    view = HarnessRegistryView.from_snapshot(
        discover_harness_registry(generated_at=datetime.now(UTC))
    )

    plan = view.gateway_smoke_plan("pi", _LING)

    assert plan.harbor_model == f"openai/{_LING}"
    assert plan.delivery().agent_kwargs == {"model_api": "openai-completions"}


def test_opencode_gateway_route_speaks_chat_completions(tmp_path: Path) -> None:
    """opencode's openai id is Responses-only, and LiteLLM's Responses bridge for a
    non-OpenAI upstream crashed opencode ("text part msg_... not found")."""
    from harbor.agents.installed.opencode import OpenCode

    view = HarnessRegistryView.from_snapshot(
        discover_harness_registry(generated_at=datetime.now(UTC))
    )
    channel = view.gateway_smoke_plan("opencode", _LING).delivery()
    env = channel.runtime_env(key="sk-test", base_url="https://gateway.test")

    agent = OpenCode(
        logs_dir=tmp_path, model_name=channel.harbor_model(_LING), extra_env=env
    )
    command = agent._build_register_config_command()

    assert command is not None
    assert '"openai-chat"' in command and "@ai-sdk/openai-compatible" in command
    assert agent._opencode_model == f"openai-chat/{_LING}"


def test_a_gateway_job_mixing_opencode_and_goose_is_one_plan() -> None:
    """opencode shares goose's default gateway channel, so one job plans both
    (an opencode-only channel kwarg once split it into two plans and failed)."""
    view = HarnessRegistryView.from_snapshot(
        discover_harness_registry(generated_at=datetime.now(UTC))
    )

    plan = view._litellm_plan(("goose", "opencode"), _LING, require_smoke=False)

    assert plan.harbor_model == f"openai/{_LING}"


def test_copilot_byok_does_not_advertise_native_openai_credentials() -> None:
    definitions = {item.name: item for item in load_native_agent_definitions()}
    copilot = definitions["copilot-cli"]
    assert copilot.credential_provider is None
    assert copilot.credential_kinds == ()
    assert not routes_openrouter_model(copilot, _LING)
    view = HarnessRegistryView.from_snapshot(discover_harness_registry())
    assert (
        view.gateway_smoke_plan("copilot-cli", _LING).protocol
        is GatewayProtocol.OPENAI_COMPATIBLE
    )
