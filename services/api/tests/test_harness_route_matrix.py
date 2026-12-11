"""Representative OpenRouter probes across every retained routing class."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from harbor.agents import agent_auth_resolution
from harbor.agents.factory import AgentFactory
from harbor.agents.installed import opencode

from ge_api.adapters import harbor_roster
from ge_api.adapters.harbor_roster import routes_openrouter_model
from ge_core.harbor.harness_registry import (
    HarnessRegistryRow,
    HarnessRegistryView,
)
from ge_core.harbor.provider_support import PINNED_HARNESS_PROVIDER_SUPPORT
from ge_core.models.agent_roster import (
    HarnessRoutingClass,
    HarnessRoutingMechanism,
    NativeAgentDefinition,
)
from ge_core.ports.gateway_route import GatewayProtocol

_LING = "openrouter/inclusionai/ling-3.0-flash-fin:free"
_SOURCE_PROVEN_OPENAI_HANDOFFS = (
    "aider",
    "mini-swe-agent",
    "swe-agent",
    "opencode",
    "opencode-v2",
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
        # Harbor 0.25 added OpenRouter to goose's provider set.
        True,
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
        "cortex-code",
        HarnessRoutingClass.UNPROVEN,
        HarnessRoutingMechanism.UNDETERMINED,
        False,
        "no LLM endpoint seam",
    ),
    (
        "hermes",
        HarnessRoutingClass.ADAPTER_ROUTING,
        HarnessRoutingMechanism.AGENT_ENV,
        True,
        None,
    ),
]


@pytest.fixture
def registry_view() -> HarnessRegistryView:
    """Serve the reviewed rows as fresh routing evidence without smoke proof."""
    return HarnessRegistryView(
        rows=tuple(
            HarnessRegistryRow(
                name=row.harness,
                classification=row.routing_class,
                routing_mechanism=row.routing_mechanism,
                accepted_providers=tuple(sorted(row.accepted_providers)),
                model_name_separator=row.model_name_separator,
                credential_channel=row.key_resolution,
                source_sha256=row.source_sha256 or None,
                gateway_protocol=row.gateway_protocol,
                gateway_blocker=row.gateway_blocker,
                gateway_smoke_proven=False,
                gateway_channel=row.gateway_channel,
            )
            for row in PINNED_HARNESS_PROVIDER_SUPPORT.values()
        ),
        freshness="fresh",
        generated_at=datetime.now(UTC),
    )


@pytest.fixture
def native_definition(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[str], NativeAgentDefinition]:
    """Discover the actual connection for just the installed harness under test."""

    def discover(harness: str) -> NativeAgentDefinition:
        """Load the one requested factory entry through the native roster adapter."""
        entries = {
            name: path
            for name, path in AgentFactory._AGENT_MAP.items()
            if name.value == harness
        }
        with monkeypatch.context() as patch:
            patch.setattr(AgentFactory, "_AGENT_MAP", entries)
            patch.setattr(harbor_roster, "CUSTOM_AGENT_BINDINGS", ())
            (row,) = harbor_roster.load_native_agent_definitions()
        return row

    return discover


@pytest.fixture
def gateway_model_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., tuple[str, str]]:
    """Resolve only the qualified fixture models without loading LiteLLM."""

    def parse_model_name(
        model: str, *, skip_model_parsing: bool = False
    ) -> tuple[str, str]:
        """Return the explicit prefix and model for the two route spellings."""
        assert model in {_LING, f"openai/{_LING}"} and not skip_model_parsing
        provider, name = model.split("/", 1)
        return provider, name

    monkeypatch.setattr(agent_auth_resolution, "parse_model_name", parse_model_name)
    monkeypatch.setattr(
        agent_auth_resolution,
        "_is_litellm_provider",
        {"openai", "openrouter"}.__contains__,
    )
    return parse_model_name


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
    registry_view: HarnessRegistryView,
    native_definition: Callable[[str], NativeAgentDefinition],
    gateway_model_lookup: Callable[..., tuple[str, str]],
) -> None:
    """Preserve distinct direct, smoke and retained routes for every routing class."""
    row = registry_view.row_for(harness)

    assert (row.classification, row.routing_mechanism) == (routing_class, mechanism)
    assert row.gateway_smoke_proven is False
    assert (
        routes_openrouter_model(native_definition(harness), _LING)
        is source_routes_direct
    )
    if error is not None:
        with pytest.raises(ValueError, match=error):
            registry_view.gateway_smoke_plan(harness, _LING)
        return

    plan = registry_view.gateway_smoke_plan(harness, _LING)
    assert plan.gateway_model == _LING
    assert plan.harbor_model == f"openai/{_LING}"
    assert plan.protocol is GatewayProtocol.OPENAI_COMPATIBLE
    with pytest.raises(ValueError, match="awaiting a retained LiteLLM smoke run"):
        registry_view.platform_litellm_plan((harness,), _LING)


@pytest.mark.parametrize(
    ("harness", "native_provider", "gateway_protocol"),
    [
        ("codex", "openai", GatewayProtocol.OPENAI_COMPATIBLE),
        ("claude-code", "anthropic", GatewayProtocol.ANTHROPIC_COMPATIBLE),
    ],
)
def test_subscription_cli_adapter_seams_do_not_claim_openrouter(
    harness: str,
    native_provider: str,
    gateway_protocol: GatewayProtocol,
    native_definition: Callable[[str], NativeAgentDefinition],
) -> None:
    """Subscription CLIs keep their native provider alongside their gateway protocol."""
    support = PINNED_HARNESS_PROVIDER_SUPPORT[harness]

    assert support.accepted_providers == frozenset({native_provider})
    assert support.routing_class is HarnessRoutingClass.SUBSCRIPTION_CLI
    assert support.routing_mechanism is HarnessRoutingMechanism.EXTERNAL_CLI
    assert support.gateway_protocol is gateway_protocol
    assert routes_openrouter_model(native_definition(harness), _LING) is False


def test_claude_code_keeps_subscription_identity_but_can_prove_gateway_route(
    registry_view: HarnessRegistryView,
) -> None:
    """Claude keeps its subscription identity and an Anthropic gateway handoff."""
    row = registry_view.row_for("claude-code")

    assert row.classification is HarnessRoutingClass.SUBSCRIPTION_CLI
    assert row.routing_mechanism is HarnessRoutingMechanism.EXTERNAL_CLI
    plan = registry_view.gateway_smoke_plan("claude-code", _LING)
    assert plan.gateway_model == _LING
    assert plan.harbor_model == _LING
    assert plan.protocol is GatewayProtocol.ANTHROPIC_COMPATIBLE


@pytest.mark.parametrize("harness", _SOURCE_PROVEN_OPENAI_HANDOFFS)
def test_source_proven_openai_handoffs_can_enter_the_smoke_workflow(
    harness: str,
    registry_view: HarnessRegistryView,
) -> None:
    """Source evidence permits a smoke run before admitting platform launches."""
    plan = registry_view.gateway_smoke_plan(harness, _LING)

    assert plan.gateway_model == _LING
    assert plan.harbor_model == f"openai/{_LING}"
    assert plan.protocol is GatewayProtocol.OPENAI_COMPATIBLE
    with pytest.raises(ValueError, match="awaiting a retained LiteLLM smoke run"):
        registry_view.platform_litellm_plan((harness,), _LING)


def test_pi_custom_endpoint_route_carries_its_model_api_kwarg(
    registry_view: HarnessRegistryView,
) -> None:
    """Harbor v0.22 Pi refuses a custom endpoint without model_api; the
    channel supplies the one Harbor's own tests pair with OPENAI_BASE_URL."""
    plan = registry_view.gateway_smoke_plan("pi", _LING)

    assert plan.harbor_model == f"openai/{_LING}"
    assert plan.delivery().agent_kwargs == {"model_api": "openai-completions"}


def test_opencode_gateway_route_speaks_chat_completions(
    tmp_path: Path,
    registry_view: HarnessRegistryView,
    gateway_model_lookup: Callable[..., tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """opencode's openai id is Responses-only, and LiteLLM's Responses bridge for a
    non-OpenAI upstream crashed opencode ("text part msg_... not found")."""
    monkeypatch.setattr(opencode, "parse_model_name", gateway_model_lookup)
    monkeypatch.setattr(
        opencode.OpenCode,
        "_parse_model_name_for_connection",
        staticmethod(gateway_model_lookup),
    )

    channel = registry_view.gateway_smoke_plan("opencode", _LING).delivery()
    env = channel.runtime_env(key="sk-test", base_url="https://gateway.test")

    agent = opencode.OpenCode(
        logs_dir=tmp_path, model_name=channel.harbor_model(_LING), extra_env=env
    )
    command = agent._build_register_config_command()

    assert command is not None
    assert '"openai-chat"' in command and "@ai-sdk/openai-compatible" in command
    assert agent._opencode_model == f"openai-chat/{_LING}"


def test_a_gateway_job_mixing_opencode_and_goose_is_one_plan(
    registry_view: HarnessRegistryView,
) -> None:
    """opencode shares goose's default gateway channel, so one job plans both
    (an opencode-only channel kwarg once split it into two plans and failed)."""
    plan = registry_view._litellm_plan(
        ("goose", "opencode"), _LING, require_smoke=False
    )

    assert plan.harbor_model == f"openai/{_LING}"


def test_copilot_byok_does_not_advertise_native_openai_credentials(
    registry_view: HarnessRegistryView,
    native_definition: Callable[[str], NativeAgentDefinition],
) -> None:
    """Copilot's real definition has a gateway handoff without native credentials."""
    copilot = native_definition("copilot-cli")
    assert copilot.credential_provider is None
    assert copilot.credential_kinds == ()
    assert not routes_openrouter_model(copilot, _LING)
    assert (
        registry_view.gateway_smoke_plan("copilot-cli", _LING).protocol
        is GatewayProtocol.OPENAI_COMPATIBLE
    )
