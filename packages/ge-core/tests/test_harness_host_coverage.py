"""Every harness GE offers has host coverage for on-demand tasks behind an allowlist."""

import json
from pathlib import Path

import pytest
from harbor.agents.agent_auth_resolution import PROVIDERS
from harbor.agents.factory import AgentFactory
from harbor.agents.installed.base import BaseInstalledAgent

from ge_cli_core.models.model_providers import MODEL_PROVIDERS
from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS
from ge_core.harbor.harness_hosts import (
    INSTALLER_HOSTS,
    UNRESOLVED_PROVIDERS,
    harness_hosts,
    provider_hosts,
    run_hosts,
)
from ge_core.harbor.host_companions import COMPANIONS
from ge_core.harbor.import_environment import local_litellm_model_cost_map
from ge_core.harbor.provider_support import PINNED_HARNESS_PROVIDER_SUPPORT

# Pre-load Harbor's LiteLLM module at collection so the one-time import is not
# charged to `test_installed_agents_are_all_covered`.
with local_litellm_model_cost_map():
    import harbor.llms.litellm_config as _harbor_litellm_config  # noqa: F401

#: Gate agents: they install nothing and call no model.
_GATE_AGENTS = {"nop", "oracle"}
#: CLIs whose model calls go to a vendor service no row or source names, or new and
#: unproven ones; refused at launch on on-demand tasks until `REVIEWED_HOSTS` has a row.
OPAQUE = {
    "acp",
    "copilot-sdk",
    "cortex-code",
    "deepseek-harness",
    "devin",
    "eve",
    "fabric",
    "kiro-cli",
    "langgraph",
    "rovodev-cli",
    "strands",
    "zcode",
}
OFFERED = sorted(
    {name.value for name in AgentFactory._AGENT_MAP}
    | {binding.name for binding in CUSTOM_AGENT_BINDINGS}
)
ENDPOINTS = set(provider_hosts(frozenset(PROVIDERS)))


@pytest.mark.parametrize("harness", OFFERED)
def test_every_offered_harness_has_on_demand_host_coverage(harness):
    """A new agent or provider with no derivable hosts fails here, not on the site."""
    hosts = harness_hosts(harness)
    assert hosts is not None, f"{harness} has no provider-support row to derive hosts"
    assert set(INSTALLER_HOSTS) <= set(hosts.setup)
    assert not set(hosts.setup) & ENDPOINTS, "a model endpoint must never open at setup"
    if harness in _GATE_AGENTS:
        return
    accepted = PINNED_HARNESS_PROVIDER_SUPPORT[harness].accepted_providers
    if harness in OPAQUE:
        assert run_hosts(harness, "anthropic/x") is None
        return
    for provider in sorted(accepted - UNRESOLVED_PROVIDERS):
        model_hosts = run_hosts(harness, f"{provider}/model")
        assert model_hosts is not None, f"{harness}: no host for {provider}"
        assert set(provider_hosts(frozenset([provider]))) <= set(model_hosts.inference)
    assert accepted or hosts.inference, f"{harness} reaches no model; add it to OPAQUE"


def test_muse_code_native_runs_reach_api_meta_ai():
    """muse-code's native model host is api.meta.ai, from reviewed_hosts."""
    hosts = run_hosts("muse-code", "meta/muse-3")
    assert hosts is not None
    assert "api.meta.ai" in hosts.inference
    assert "dev.meta.ai" in harness_hosts("muse-code").setup


def test_the_opaque_list_is_exactly_the_uncovered_harnesses():
    """Adding an opaque CLI is a reviewed change to OPAQUE, never a silent refusal."""
    uncovered = {
        harness
        for harness in OFFERED
        if harness not in _GATE_AGENTS
        and not PINNED_HARNESS_PROVIDER_SUPPORT[harness].accepted_providers
        and not harness_hosts(harness).inference
    }
    assert uncovered == OPAQUE


def test_installed_agents_are_all_covered():
    """Every installed CLI, the kind that installs inside the container, is covered."""
    installed = [
        name.value
        for name in AgentFactory._AGENT_MAP
        if issubclass(AgentFactory.get_agent_class(name), BaseInstalledAgent)
    ]
    assert installed
    assert all(harness_hosts(name) is not None for name in installed)


SNAPSHOT = Path(__file__).parent / "fixtures" / "harness_hosts.json"


def test_derived_hosts_match_the_reviewed_snapshot():
    """A Harbor bump that widens any harness's egress shows up as a snapshot diff."""
    derived = {
        name: {"setup": list(hosts.setup), "inference": list(hosts.inference)}
        for name in OFFERED
        if (hosts := harness_hosts(name)) is not None
    }
    expected = json.loads(SNAPSHOT.read_text()) if SNAPSHOT.exists() else None
    assert derived == expected, (
        f"derived hosts changed; review the diff, then rewrite {SNAPSHOT.name}"
    )


@pytest.mark.parametrize(
    ("harness", "kept", "dropped"),
    [
        ("kimi-code", set(), {"api.moonshot.ai"}),
        ("grok-build", {"x.ai"}, {"docs.x.ai", "openrouter.ai", "api.openai.com"}),
        ("junie", {"junie.jetbrains.com"}, set()),
        ("swe-agent", set(), {"mini-swe-agent.com"}),
    ],
)
def test_setup_takes_only_installer_urls_from_source(harness, kept, dropped):
    """Docs and API URLs in an agent's source never open at setup; installers do."""
    setup = set(harness_hosts(harness).setup)
    assert kept <= setup
    assert not dropped & setup


@pytest.mark.parametrize(
    "provider",
    [provider for provider in MODEL_PROVIDERS.values() if provider.harness],
    ids=lambda provider: provider.id,
)
def test_every_cli_provider_reaches_its_model_on_an_on_demand_task(provider):
    """A subscription CLI's own models run behind an allowlist instead of being refused
    at launch, as grok-build's `xai/` models were on 2026-10-19."""
    hosts = run_hosts(provider.harness, provider.harbor_model_name("model"))
    assert hosts is not None, f"{provider.harness} has no host for its own sign-in"
    assert hosts.inference


@pytest.mark.parametrize("harness", OFFERED)
def test_setup_carries_the_companions_of_every_host_it_lists(harness):
    """An installer behind a listed host that redirects (uv's astral.sh) can finish."""
    hosts = harness_hosts(harness)
    if hosts is None:
        pytest.skip("not an offered harness")
    setup = set(hosts.setup)
    missing = {c for h in setup for c in COMPANIONS.get(h, ()) if c not in setup}
    assert not missing, f"{harness} setup lacks {sorted(missing)}"
