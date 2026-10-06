"""Hosted conversion refuses unusable network and memory policies before writes."""

import json
from unittest.mock import AsyncMock

import pytest
from test_phase_runtime_feedback import phase_probe as phase_probe
from test_runtime import harness as harness

from ge_core.config import Skill2EnvSettings
from ge_core.plugins.skill2env import engine


@pytest.fixture
def observed(harness, monkeypatch):
    """Observe real code, CAS and journal edges without replacing their behavior."""
    runner, _, _, named, _, _ = harness
    code = AsyncMock(wraps=runner._code.env)
    monkeypatch.setattr(runner._code, "env", code)
    journal = AsyncMock(wraps=named.write)
    monkeypatch.setattr(named, "write", journal)
    return harness, code, journal


def assert_no_writes(observed):
    """Readiness refusal precedes credentials, control records and wheel shipping."""
    (_, batch, secrets, _, _, _), code, journal = observed
    assert not batch.requests and secrets.ensure_calls == 0
    code.assert_not_awaited()
    journal.assert_not_awaited()


@pytest.mark.parametrize(
    "hosts",
    [
        ["*.example.com"],
        ["PYPI.ORG"],
        ["pypi.org", "pypi.org"],
        [f"host-{index}.example.com" for index in range(129)],
        ["https://pypi.org"],
        ["127.0.0.1"],
    ],
)
async def test_generation_hosts_refuse_before_hosted_writes(observed, hosts):
    """Runtime-invalid generation hosts cannot create secrets or consume capacity."""
    (runner, _, _, _, _, spec), _, _ = observed
    runner.settings.skill2env.generation_allowed_hosts = hosts
    with pytest.raises(ValueError, match="generation_allowed_hosts"):
        await runner.submit(spec)
    assert_no_writes(observed)


@pytest.mark.parametrize("workers,memory_mb", [(1, 2565), (4, 2583)])
async def test_creator_budget_below_runtime_minimum_refuses_writes(
    observed, workers, memory_mb
):
    """One MiB below the host reserve plus Docker worker minima fails readiness."""
    (runner, _, _, _, _, spec), _, _ = observed
    runner.settings.skill2env.max_parallel_workers = workers
    runner.settings.skill2env.memory_mb = memory_mb
    with pytest.raises(ValueError, match="creator_memory"):
        await runner.submit(spec)
    assert_no_writes(observed)


@pytest.mark.parametrize("workers,memory_mb", [(1, 2566), (4, 2584)])
@pytest.mark.parametrize("hosts", [[], ["pypi.org"]])
async def test_exact_creator_minimum_reaches_runtime_with_host_overrides(
    harness, phase_probe, monkeypatch, workers, memory_mb, hosts
):
    """Accepted frozen policies produce the Docker minimum for each creator."""
    runner, batch, _, _, _, spec = harness
    settings = runner.settings.skill2env
    settings.max_parallel_workers, settings.memory_mb = workers, memory_mb
    settings.generation_allowed_hosts = settings.build_allowed_hosts = hosts
    await runner.submit(spec)
    frozen = json.loads(batch.requests[0].plain_env["GE_SKILL2ENV_POLICY"])
    assert frozen["allowed_hosts"] == frozen["build_allowed_hosts"] == hosts
    assert frozen["memory_mb"] == memory_mb
    phase_probe.policy.update(frozen)
    limits = []

    def create(request, auth, work, *args, container_args, **kwargs):
        """Capture actual creator cgroup flags from the trusted phase runtime."""
        limits.append(container_args[container_args.index("--memory") + 1])
        root = work / "candidates"
        root.mkdir()
        (root / "inventory.json").write_text("{}")
        return root

    monkeypatch.setattr(engine, "generate_candidates", create)
    await phase_probe.run("generation")
    assert limits == ["6m"]


def test_docker_readiness_keeps_hosted_preflight_optional():
    """Docker settings retain their own credential and resource requirements."""
    settings = Skill2EnvSettings(
        enabled=True,
        backend="docker",
        codex_image="sha256:" + "a" * 64,
        isolation_policy_version="1",
        generation_allowed_hosts=["example.com"],
        memory_mb=1024,
    )
    assert (
        settings.missing(
            egress_sidecar_image="registry.example/egress@sha256:" + "e" * 64
        )
        == []
    )
