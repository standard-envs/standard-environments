"""A grader VM smaller than its task's declaration lowers the trial's container
limits to what it holds, through the environment Harbor inherits from the runner."""

from __future__ import annotations

from pathlib import Path

import pytest
from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths
from test_image_sources import source_task

from ge_core.harbor.guarded_environment import (
    CONTAINER_CPUS_ENV,
    CONTAINER_MEMORY_ENV,
    GuardedDockerEnvironment,
)


def _environment(
    tmp_path: Path, declared: EnvironmentConfig
) -> GuardedDockerEnvironment:
    """A guarded environment for a task declaring *declared*, as a lane builds it."""
    root = source_task(tmp_path / "task")
    (root / "environment" / "docker-compose.yaml").write_text(
        "services:\n  main:\n    build: .\n"
    )
    trial = TrialPaths(tmp_path / "trial")
    trial.trial_dir.mkdir()
    return GuardedDockerEnvironment(
        environment_dir=root / "environment",
        environment_name="limits",
        session_id="limits",
        trial_paths=trial,
        task_env_config=declared,
    )


def test_the_vms_lowered_limits_reach_compose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """4 CPUs, 8 GiB declared on a 2-vCPU, 8 GiB grader VM: Docker gets 2 and 6144M."""
    monkeypatch.setenv(CONTAINER_CPUS_ENV, "2")
    monkeypatch.setenv(CONTAINER_MEMORY_ENV, "6144")
    env = _environment(tmp_path, EnvironmentConfig(cpus=4, memory_mb=8192))
    assert (env._env_vars.cpus, env._env_vars.memory) == (2, "6144M")


def test_without_lowered_limits_the_declaration_stands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No limit from the VM: Harbor's own values pass through."""
    monkeypatch.delenv(CONTAINER_CPUS_ENV, raising=False)
    monkeypatch.delenv(CONTAINER_MEMORY_ENV, raising=False)
    env = _environment(tmp_path, EnvironmentConfig(cpus=4, memory_mb=8192))
    assert (env._env_vars.cpus, env._env_vars.memory) == (4, "8192M")


def test_a_vm_limit_never_raises_or_adds_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A limit above the declaration keeps the declaration; none declared stays none."""
    monkeypatch.setenv(CONTAINER_CPUS_ENV, "8")
    monkeypatch.setenv(CONTAINER_MEMORY_ENV, "6144")
    env = _environment(tmp_path, EnvironmentConfig(cpus=4))
    assert (env._env_vars.cpus, env._env_vars.memory) == (4, None)


async def test_the_vms_lowered_limits_reach_the_resources_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Harbor's resources override sets `main`'s CPUs from the task, not the VM; 4 on a
    2-vCPU grader made Docker refuse the replayed agent container (job 52f6ad09)."""
    import json

    monkeypatch.setenv(CONTAINER_CPUS_ENV, "2")
    monkeypatch.setenv(CONTAINER_MEMORY_ENV, "6144")
    env = _environment(tmp_path, EnvironmentConfig(cpus=4, memory_mb=8192))

    main = json.loads((await env._write_resources_compose_file()).read_text())[
        "services"
    ]["main"]

    assert (main["cpus"], main["mem_limit"]) == (2.0, "6144m")
