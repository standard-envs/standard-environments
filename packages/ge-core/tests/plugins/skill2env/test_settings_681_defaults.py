"""Shared Skill2Env defaults reach frozen phase policy without registry drift."""

from __future__ import annotations

import json

import pytest
from test_runtime import harness as harness

from ge_core.config import Skill2EnvSettings
from ge_core.harbor import source_network
from ge_core.plugins.skill2env import contracts

_DOCKER_IMAGE = "docker.io/library/python:3.12-slim-bookworm"
_PACKAGE_HOSTS = {
    "deb.debian.org",
    "security.debian.org",
    "archive.ubuntu.com",
    "security.ubuntu.com",
    "pypi.org",
    "files.pythonhosted.org",
    "registry.npmjs.org",
    "snapshot.debian.org",
}


async def test_default_build_policy_allows_approved_docker_delivery(harness):
    """The submitted build proxy policy permits every approved Docker Hub endpoint."""
    runner, batch, _, _, _, spec = harness
    await runner.submit(spec)
    frozen = json.loads(batch.requests[0].plain_env["GE_SKILL2ENV_POLICY"])
    hosts = frozen["build_allowed_hosts"]
    approved = source_network.registry_fetch_policy({"python": _DOCKER_IMAGE})
    assert set(hosts) == set(approved.allowed_hosts) | _PACKAGE_HOSTS
    parsed = source_network.build_network_policy(
        {"mode": "allowlist", "allowed_hosts": hosts}
    )
    assert parsed.allowed_hosts == tuple(hosts)


@pytest.mark.parametrize("registry", ["generation", "build"])
async def test_shared_registry_additions_reach_new_phase_policy(
    harness, monkeypatch, registry
):
    """A reviewed shared host addition propagates to new hosted settings and VMs."""
    runner, batch, _, _, _, spec = harness
    added = "new-provider.example.com"
    if registry == "generation":
        monkeypatch.setattr(
            contracts,
            "DEFAULT_GENERATION_HOSTS",
            (*contracts.DEFAULT_GENERATION_HOSTS, added),
        )
    else:
        original = source_network.registry_fetch_policy

        def expanded_registry(images):
            """Model an approved Docker Hub delivery addition to the shared registry."""
            policy = original(images)
            return source_network.BuildNetworkPolicy(
                policy.mode, (*policy.allowed_hosts, added)
            )

        monkeypatch.setattr(source_network, "registry_fetch_policy", expanded_registry)
    defaults = Skill2EnvSettings()
    field = f"{registry}_allowed_hosts"
    setattr(runner.settings.skill2env, field, getattr(defaults, field))
    await runner.submit(spec)
    frozen = json.loads(batch.requests[0].plain_env["GE_SKILL2ENV_POLICY"])
    key = "allowed_hosts" if registry == "generation" else "build_allowed_hosts"
    assert added in frozen[key]
    if registry == "generation":
        assert frozen[key] == list(contracts.DEFAULT_GENERATION_HOSTS)


@pytest.mark.parametrize("field", ["generation_allowed_hosts", "build_allowed_hosts"])
def test_host_default_lists_are_independent(field):
    """Changing one settings instance cannot change another or the shared tuple."""
    first, second = Skill2EnvSettings(), Skill2EnvSettings()
    original = list(getattr(second, field))
    getattr(first, field).append("extra.example.com")
    assert getattr(second, field) == original
    assert Skill2EnvSettings().generation_allowed_hosts == list(
        contracts.DEFAULT_GENERATION_HOSTS
    )


@pytest.mark.parametrize("field", ["generation_allowed_hosts", "build_allowed_hosts"])
@pytest.mark.parametrize("hosts", [[], ["private.example.com"]])
def test_explicit_host_overrides_are_preserved(field, hosts):
    """Operators can disable egress or replace defaults with an exact custom list."""
    settings = Skill2EnvSettings.model_validate({field: hosts})
    assert getattr(settings, field) == hosts
