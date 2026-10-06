"""Hosted resource limits must fit the selected VM and fixed validation trial."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from harbor.job import Job
from test_runtime import harness as harness
from test_settings_681_preflight import assert_no_writes
from test_settings_681_preflight import observed as observed

from ge_core.config import Skill2EnvSettings
from ge_core.plugins.skill2env.contracts import CREATOR_MEMORY_RESERVE_MB
from ge_core.plugins.skill2env.runtime import SecuredHarborTrialRunner


@pytest.mark.parametrize(
    "machine,cpus,memory_mb,reason",
    [
        ("n2-custom-8-16384", 9, 16384, "cpus"),
        ("n2-custom-8-16384", 8, 16385, "memory_mb"),
        ("n2-standard-8", 8, 16384, "machine_type"),
        ("e2-medium", 2, 4096, "machine_type"),
        ("e2-custom-medium-4096", 2, 4096, "machine_type"),
        ("n2-custom-8", 8, 16384, "machine_type"),
        ("n2-custom-8-bad", 8, 16384, "machine_type"),
        ("n2-custom-8-0", 8, 16384, "machine_type"),
        ("n2-custom-8-16384-invalid", 8, 16384, "machine_type"),
        ("custom-1-4096", 1, 4096, "cpus"),
        ("n2-custom-2-3072", 2, 3072, "memory_mb"),
        ("n2-custom-2-4096", 2, 4096, "memory_mb"),
        ("n2-custom-2-6655", 2, 6655, "memory_mb"),
    ],
)
async def test_unfit_or_unverifiable_vm_refuses_before_writes(
    observed, machine, cpus, memory_mb, reason
):
    """Invalid capacity cannot create a credential, ship code or allocate a VM."""
    (runner, _, _, _, _, spec), _, _ = observed
    settings = runner.settings.skill2env
    settings.machine_type, settings.cpus, settings.memory_mb = machine, cpus, memory_mb
    with pytest.raises(ValueError, match=reason):
        await runner.submit(spec)
    assert_no_writes(observed)


@pytest.mark.parametrize(
    "machine,cpus,memory_mb",
    [
        ("n2-custom-8-16384", 8, 16384),
        ("n2-custom-8-16384", 4, 8192),
        ("n2-custom-8-16384-ext", 8, 16384),
        ("custom-2-6656", 2, 6656),
        ("n2-custom-2-6656", 2, 6656),
        ("n2-custom-8-16384", 1, 2584),
    ],
)
async def test_fitting_limits_preserve_machine_and_frozen_generation_budget(
    harness, machine, cpus, memory_mb
):
    """Equal or lower generation budgets retain the operator's selected VM."""
    runner, batch, _, _, _, spec = harness
    settings = runner.settings.skill2env
    settings.machine_type, settings.cpus, settings.memory_mb = machine, cpus, memory_mb
    await runner.submit(spec)
    assert batch.requests[0].machine_type == machine
    frozen = json.loads(batch.requests[0].plain_env["GE_SKILL2ENV_POLICY"])
    assert (frozen["cpus"], frozen["memory_mb"]) == (cpus, memory_mb)


def test_validation_trial_fits_minimum_admitted_vm(tmp_path, monkeypatch):
    """The fixed Harbor workload plus host/helpers fit a two-CPU, 6656-MiB VM."""
    trial = SimpleNamespace(
        trial_name="trial",
        exception_info=None,
        verifier_result=SimpleNamespace(rewards={"artifact": 1.0}),
    )
    create = AsyncMock(
        return_value=SimpleNamespace(
            job_dir=tmp_path / "jobs" / "oracle",
            run=AsyncMock(return_value=SimpleNamespace(trial_results=[trial])),
        )
    )
    monkeypatch.setattr(Job, "create", create)
    SecuredHarborTrialRunner().run(
        tmp_path / "task", agent="oracle", jobs_dir=tmp_path / "jobs"
    )
    assert create.call_args is not None
    environment = create.call_args.args[0].environment
    assert environment.override_cpus == 2
    assert environment.override_memory_mb == 4096
    assert environment.override_memory_mb + CREATOR_MEMORY_RESERVE_MB == 6656


def test_docker_readiness_does_not_bind_limits_to_hosted_machine():
    """Local Docker settings keep their independent resource limits."""
    settings = Skill2EnvSettings(
        enabled=True,
        backend="docker",
        codex_image="sha256:" + "a" * 64,
        isolation_policy_version="1",
        machine_type="e2-medium",
        cpus=32,
        memory_mb=131072,
    )
    assert (
        settings.missing(
            egress_sidecar_image="registry.example/egress@sha256:" + "e" * 64
        )
        == []
    )
