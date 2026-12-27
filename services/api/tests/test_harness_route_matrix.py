"""Representative OpenRouter probes across every retained routing class."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from credential_vault_support import stored_key
from harbor.agents import agent_auth_resolution
from harbor.agents.factory import AgentFactory
from harbor.agents.installed import opencode

from ge_api.adapters import harbor_roster
from ge_api.adapters.harbor_roster import (
    credential_requirement_for_agent,
    routes_openrouter_model,
)
from ge_api.services import credentials
from ge_api.services.plugin_runs import owner_seat_route
from ge_cli_core.models.credential import GATEWAY_KINDS
from ge_cli_core.models.model_providers import (
    PROXY_PROVIDERS,
    litellm_byok_provider,
    provider_for_harness,
)
from ge_cli_core.models.platform_gateway_providers import PLATFORM_GATEWAY_PROVIDERS
from ge_cli_core.team import SeatCredential
from ge_core.cli_listing import listing_provider_id, listing_row
from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS
from ge_core.harbor.harness_registry import (
    HarnessRegistryRow,
    HarnessRegistryView,
)
from ge_core.harbor.import_environment import local_litellm_model_cost_map
from ge_core.harbor.provider_support import (
    PINNED_HARNESS_PROVIDER_SUPPORT,
    TeamCredential,
    resolve_team_seat,
    supports_proxy,
    team_cli_route,
    team_owner_route,
)
from ge_core.models.agent_roster import (
    HarnessRoutingClass,
    HarnessRoutingMechanism,
    NativeAgentDefinition,
)
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
)
from ge_core.ports.gateway_route import GatewayProtocol
from ge_core.ports.model_gateway import CatalogFreshness, CatalogModel, ModelCatalog

_LING = "openrouter/inclusionai/ling-3.0-flash-fin:free"
_KEY = UUID(int=1)
#: A model as each provider's own list spells it, where its row is particular.
_LISTED = {
    CredentialProvider.ANTHROPIC: "claude-opus-5-6",
    CredentialProvider.ANTIGRAVITY: "gemini-3-pro",
    CredentialProvider.OPENROUTER: "z-ai/glm-5",
    CredentialProvider.XAI: "grok-5",
}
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
            custom = tuple(b for b in CUSTOM_AGENT_BINDINGS if b.name == harness)
            patch.setattr(harbor_roster, "CUSTOM_AGENT_BINDINGS", custom)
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


@pytest.fixture(scope="module")
def _litellm_loaded() -> None:
    """Import LiteLLM once, which one harness's class needs, outside any test's time."""
    with local_litellm_model_cost_map():
        import harbor.agents.terminus_2  # noqa: F401


def _team_refusal(
    harness: str, provider: CredentialProvider, kind: CredentialKind
) -> str | None:
    """Why no seat of *harness* runs a model this key lists with tiers, or None when one
    does, at a tier or at none."""
    try:
        route = team_cli_route(harness, provider, kind)
    except ValueError as exc:
        return str(exc)
    row = route.catalog_provider
    tiers = tuple(sorted(row.effort_values)) or ("low", "high")
    model = _LISTED.get(provider, "gpt-6-luna")
    listing = listing_row(listing_provider_id(row)) if route.mode != "proxy" else None
    catalog = ModelCatalog(
        provider,
        _KEY,
        "stored",
        CatalogFreshness.FRESH,
        (
            CatalogModel(
                model,
                row.harbor_model_name(model),
                model,
                provider=provider.value,
                efforts=tiers,
            ),
        ),
        datetime(2026, 12, 23, tzinfo=UTC),
        None,
        None,
        provider_total=1,
        listed_release="1" if listing is not None and listing.per_version else None,
    )
    funding = TeamCredential(
        _KEY, CredentialRole.AGENT, provider, kind, route.mode, catalog
    )
    requested = model
    refusals = []
    for effort in (None, *tiers):
        try:
            resolve_team_seat(
                {"cli": harness, "model": requested, "reasoning": effort},
                SeatCredential(credential_id=_KEY),
                version=None,
                credential=funding,
            )
        except ValueError as exc:
            refusals.append(str(exc))
        else:
            return None
    return "; ".join(refusals)


@pytest.mark.usefixtures("_litellm_loaded")
@pytest.mark.parametrize("harness", PINNED_HARNESS_PROVIDER_SUPPORT)
async def test_a_team_seat_refuses_nothing_an_ordinary_run_takes(
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    registry_view: HarnessRegistryView,
    native_definition: Callable[[str], NativeAgentDefinition],
    gateway_model_lookup: Callable[..., tuple[str, str]],
) -> None:
    """Every provider and kind an ordinary run of *harness* admits runs a team seat: its
    own sign-in or key, a CLI proxy, a gateway key and OpenRouter's direct key."""
    definition = native_definition(harness)
    own = credential_requirement_for_agent(harness, definitions={harness: definition})
    takes = {(own[0], kind) for kind in own[1]} if own else set()
    if supports_proxy(harness):
        named_key = AsyncMock()
        session = AsyncMock()
        monkeypatch.setattr(credentials, "assert_usable_for_run", named_key)
        monkeypatch.setattr(
            credentials, "credential_requirements_for_agents", lambda _: [own]
        )
        accepted: set[CredentialProvider] = set()
        for provider in PROXY_PROVIDERS:
            key = stored_key(provider, CredentialKind.API_PROXY, secret_ref="test")
            named_key.return_value = key
            try:
                selected = await credentials.select_credentials_for_job(
                    session,
                    user_id=key.user_id,
                    agents=[harness],
                    agent_credential_id=key.credential_id,
                )
            except credentials.CredentialUnusable:
                continue
            assert selected[CredentialRole.AGENT] is key
            accepted.add(provider)
        row = provider_for_harness(harness)
        expected = {
            provider
            for provider in PROXY_PROVIDERS
            if row is None
            or not row.native_models_only
            or provider is row.credential_provider
        }
        assert accepted == expected
        takes |= {(provider, CredentialKind.API_PROXY) for provider in accepted}
    for provider in CredentialProvider:
        if (row := litellm_byok_provider(provider)) is None:
            continue
        try:
            registry_view.gateway_smoke_plan(harness, f"{row.harbor_model_prefix}/m")
        except ValueError:
            continue
        takes |= {(provider, kind) for kind in GATEWAY_KINDS}
    if routes_openrouter_model(definition, _LING):
        takes.add((CredentialProvider.OPENROUTER, CredentialKind.API_KEY))

    refused = {
        (provider.value, kind.value, why)
        for provider, kind in takes
        if (why := _team_refusal(harness, provider, kind))
    }
    assert refused == set()


@pytest.mark.usefixtures("_litellm_loaded")
@pytest.mark.parametrize("harness", PINNED_HARNESS_PROVIDER_SUPPORT)
def test_an_owner_paid_seat_takes_every_route_an_ordinary_run_does(
    harness: str, registry_view: HarnessRegistryView
) -> None:
    """Every platform provider's model that an ordinary gateway run of *harness* takes
    runs a seat of it, on the same protocol."""
    # OpenRouter's own names carry their maker, and the other rows' need none.
    models = ["openrouter/maker/m", "cheaperinference/m", "deepseek/m"]
    assert {model.partition("/")[0] for model in models} == {
        *PLATFORM_GATEWAY_PROVIDERS
    }
    for model in models:
        try:
            plan = registry_view.gateway_smoke_plan(harness, model)
        except ValueError:
            continue
        route = team_owner_route(harness, model)
        provider = route.catalog_provider.credential_provider
        assert provider is not None
        columns = owner_seat_route(
            {
                "provider": provider.value,
                "kind": None,
                "route": route.mode,
                "protocol": route.protocol,
                "harness": route.harness,
                "model": model,
            }
        )
        assert columns["protocol"] == plan.protocol.value
        assert provider.value == model.partition("/")[0]
