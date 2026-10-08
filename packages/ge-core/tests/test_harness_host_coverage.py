"""Every harness GE offers has host coverage for on-demand tasks behind an allowlist."""

import json
from pathlib import Path

import pytest
from harbor.agents.factory import AgentFactory
from harbor.agents.installed.base import BaseInstalledAgent

from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS
from ge_core.harbor.harness_hosts import (
    INSTALLER_HOSTS,
    UNRESOLVED_PROVIDERS,
    harness_hosts,
    provider_hosts,
)
from ge_core.harbor.provider_support import PINNED_HARNESS_PROVIDER_SUPPORT

#: Gate agents: they install nothing and call no model.
_GATE_AGENTS = {"nop", "oracle"}
OFFERED = sorted(
    {name.value for name in AgentFactory._AGENT_MAP}
    | {binding.name for binding in CUSTOM_AGENT_BINDINGS}
)


@pytest.mark.parametrize("harness", OFFERED)
def test_every_offered_harness_has_on_demand_host_coverage(harness):
    """A new agent or provider with no derivable hosts fails here, not on the site."""
    hosts = harness_hosts(harness)
    assert hosts is not None, f"{harness} has no provider-support row to derive hosts"
    assert set(INSTALLER_HOSTS) <= set(hosts.setup)
    if harness in _GATE_AGENTS:
        return
    for provider in PINNED_HARNESS_PROVIDER_SUPPORT[harness].accepted_providers:
        assert provider in UNRESOLVED_PROVIDERS or set(
            provider_hosts(frozenset([provider]))
        ) <= set(hosts.inference), f"{harness}: no endpoint for provider {provider}"
    assert not set(hosts.setup) & set(hosts.inference)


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
