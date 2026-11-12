"""A plugin harness runs any API key the gateway can call; a sign-in keeps its own
provider. Admission only: launch and Task QA are covered in their own suites."""

import pytest

from ge_api.db.tables import UserCredential
from ge_api.services.plugin_runs import PluginRunRefused, _check_route
from ge_core.models.credential import CredentialKind, CredentialProvider

#: A published skill with no graph, as every vendor CLI here runs.
SKILL_FILES = ("SKILL.md", "VERSION")

#: Every provider with an own-key upstream row (`PROVIDER_UPSTREAMS`).
GATEWAY_PROVIDERS = [
    CredentialProvider.ANTHROPIC,
    CredentialProvider.OPENAI,
    CredentialProvider.OPENROUTER,
    CredentialProvider.CHEAPERINFERENCE,
    CredentialProvider.DEEPSEEK,
]


def _credential(provider: CredentialProvider, kind: CredentialKind) -> UserCredential:
    """The credential row admission reads, with only the fields it uses."""
    return UserCredential(provider=provider, kind=kind)


#: A published skill whose include folder holds a LangGraph project (alert triage).
GRAPH_SKILL_FILES = ("SKILL.md", "VERSION", "graph/langgraph.json")


@pytest.mark.parametrize("provider", GATEWAY_PROVIDERS)
def test_a_graph_harness_is_admitted_on_every_gateway_key(
    provider: CredentialProvider,
) -> None:
    """langgraph reads its key from the Anthropic channel, so the gateway serves it any
    own key, the rule the plugin picker offers it by."""
    _check_route(
        "langgraph",
        _credential(provider, CredentialKind.API_KEY),
        skill_files=GRAPH_SKILL_FILES,
    )


@pytest.mark.parametrize("agent", ["claude-code", "codex"])
@pytest.mark.parametrize("provider", GATEWAY_PROVIDERS)
def test_an_api_key_of_every_gateway_provider_is_admitted_for_every_gateway_harness(
    agent: str, provider: CredentialProvider
) -> None:
    """The harness speaks its own protocol to the gateway and the key's provider is
    the upstream, so no pairing of the two is refused."""
    _check_route(
        agent, _credential(provider, CredentialKind.API_KEY), skill_files=SKILL_FILES
    )


@pytest.mark.parametrize(
    ("agent", "provider", "reason"),
    [
        ("codex", CredentialProvider.GOOGLE, "gateway cannot call Google"),
        ("claude-code", CredentialProvider.XAI, "gateway cannot call xAI"),
        (
            "antigravity-cli",
            CredentialProvider.OPENAI,
            "antigravity-cli takes a sign-in",
        ),
        ("grok-build", CredentialProvider.OPENAI, "grok-build takes a sign-in"),
        ("grok-build", CredentialProvider.XAI, "grok-build takes a sign-in"),
    ],
)
def test_a_key_the_gateway_cannot_call_or_a_harness_without_a_channel_refuses_the_key(
    agent: str, provider: CredentialProvider, reason: str
) -> None:
    """A provider with no upstream row cannot be routed, and a harness whose row takes
    no API key has no gateway channel to carry one; each is refused, naming which."""
    with pytest.raises(PluginRunRefused, match=reason) as error:
        _check_route(
            agent,
            _credential(provider, CredentialKind.API_KEY),
            skill_files=SKILL_FILES,
        )

    assert error.value.code == "route_not_offered"


def test_a_sign_in_still_needs_its_harnesss_own_provider() -> None:
    """A subscription login reaches its own harness directly, so it cannot be another
    provider's: only an API key crosses providers, through the gateway."""
    signin = CredentialKind.OAUTH_SUBSCRIPTION

    _check_route(
        "claude-code",
        _credential(CredentialProvider.ANTHROPIC, signin),
        skill_files=SKILL_FILES,
    )
    for agent, provider in [
        ("codex", CredentialProvider.ANTHROPIC),
        ("claude-code", CredentialProvider.OPENAI),
    ]:
        with pytest.raises(PluginRunRefused) as error:
            _check_route(agent, _credential(provider, signin), skill_files=SKILL_FILES)
        assert error.value.code == "route_not_offered"
