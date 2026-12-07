"""Fast unit tests for team runner wiring: LocalHarborRunner, sizing, build script."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from ge_core.adapters.local_runner import LocalHarborRunner, UnsafeModelRoute
from ge_core.gcp_batch.shape import (
    DeclaredTask,
    sized_for,
    team_vm_resources,
)
from ge_core.harbor.team_environment import (
    TEAM_AGENT_IMPORT_PATH,
    TEAM_AGENT_NAME,
    TEAM_ENVIRONMENT_IMPORT_PATH,
)
from ge_core.ports.runner import JobSpec

BUILD_SCRIPT = (
    Path(__file__).resolve().parents[3] / "scripts" / "build_batch_runner_image.py"
)


def _load_build_script():
    spec = importlib.util.spec_from_file_location(
        "build_batch_runner_image_team", BUILD_SCRIPT
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_local_runner_renders_team_job_with_ge_docker_and_single_concurrency(
    tmp_path: Path,
) -> None:
    runner = LocalHarborRunner(work_dir=tmp_path, n_concurrent_trials=4)
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={
            "agents": [
                {
                    "name": TEAM_AGENT_NAME,
                    "kwargs": {"harness": "codex", "orchestration": "lead"},
                }
            ],
            "tasks": [{"path": str(tmp_path / "hello-team")}],
            "environment": {"kwargs": {"n_agents": 2, "backend": "docker"}},
        },
        environment="docker",
    )
    rendered = runner._render_config(spec)

    assert rendered["agents"][0]["import_path"] == TEAM_AGENT_IMPORT_PATH
    assert rendered["agents"][0]["kwargs"] == {
        "harness": "codex",
        "orchestration": "lead",
    }
    assert rendered["environment"]["import_path"] == TEAM_ENVIRONMENT_IMPORT_PATH
    assert rendered["environment"]["kwargs"] == {
        "n_agents": 2,
        "backend": "ge-docker",
        "hub_size_at": "start",
    }
    assert "enable_ssh" not in rendered["environment"]["kwargs"]
    assert "auto_mounting" not in rendered["environment"]["kwargs"]
    assert rendered["n_concurrent_trials"] == 1


def test_local_runner_rejects_unadmitted_team_agent_kwargs(tmp_path: Path) -> None:
    runner = LocalHarborRunner(work_dir=tmp_path)
    for bad in ("/tmp/custom.py", "local_script.py"):
        spec = JobSpec(
            job_id=uuid4(),
            harbor_job_config={
                "agents": [
                    {
                        "name": TEAM_AGENT_NAME,
                        "kwargs": {"orchestration": bad},
                    }
                ],
                "tasks": [{"path": str(tmp_path / "hello-team")}],
            },
            environment="docker",
        )
        with pytest.raises(UnsafeModelRoute, match="bundled strategy"):
            runner._render_config(spec)


def test_local_runner_rejects_mixed_team_and_single_agents(tmp_path: Path) -> None:
    runner = LocalHarborRunner(work_dir=tmp_path)
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={
            "agents": [
                {"name": TEAM_AGENT_NAME},
                {"name": "codex"},
            ],
            "tasks": [{"path": str(tmp_path / "hello-team")}],
        },
        environment="docker",
    )
    with pytest.raises(UnsafeModelRoute, match="Cannot mix team-agent"):
        runner._render_config(spec)


@pytest.mark.parametrize(
    ("n_agents", "task_cpus", "task_mem", "hub_cpus", "hub_mem", "base", "expected"),
    [
        # hello-team (undeclared -> 1c/2G per container, k=2 -> 3c/6G + 2G reserve = 8G)
        (2, 0, 0, None, None, "e2-standard-4", "e2-standard-4"),
        # k=1 (2c/4G + 2c/4G hub -> 4c/8G + 2G reserve = 10G)
        (1, 2, 4096, 2, 4096, "e2-standard-4", "e2-standard-4"),
        # k=2 CooperBench (2c/4G x2 + 2c/4G hub -> 6c/12G + 2G reserve = 14G)
        (2, 2, 4096, 2, 4096, "e2-standard-4", "e2-standard-8"),
        (2, 2, 4096, 2, 4096, "n2-standard-4", "n2-standard-8"),
        # k=4 MAC (2c/4G x4 + 2c/4G hub -> 10c/20G + 2G reserve = 22G)
        (4, 2, 4096, 2, 4096, "e2-standard-4", "e2-standard-16"),
        (4, 2, 4096, 2, 4096, "n2-standard-4", "n2-standard-16"),
        # k=8 MAC (2c/4G x8 + 2c/4G hub -> 18c/36G + 2G reserve = 38G)
        (8, 2, 4096, 2, 4096, "e2-standard-4", "e2-standard-32"),
        (8, 2, 4096, 2, 4096, "n2-standard-4", "n2-standard-32"),
        # k=8 heavy (4c/8G x8 + 2c/4G hub -> 34c/68G + 2G reserve = 70G)
        (8, 4, 8192, 2, 4096, "n2-standard-4", "n2-standard-48"),
    ],
)
def test_team_vm_sizing_matches_documented_table(
    n_agents: int,
    task_cpus: int,
    task_mem: int,
    hub_cpus: int | None,
    hub_mem: int | None,
    base: str,
    expected: str,
) -> None:
    task = DeclaredTask(
        cpus=task_cpus,
        memory_mib=task_mem,
        task_cpus=task_cpus,
        task_memory_mib=task_mem,
    )
    cpus, mem = team_vm_resources(
        task, n_agents=n_agents, hub_cpus=hub_cpus, hub_memory_mib=hub_mem
    )
    assert (
        sized_for(base, cpus, mem, at_once=1, declared=True, reserve=True) == expected
    )


def test_build_batch_runner_image_pins_team_toolchain() -> None:
    mod = _load_build_script()
    assert len(mod.BESPOKELABS_SANDBOX_COMMIT) == 40
    assert len(mod.MULTI_AGENT_HARNESS_COMMIT) == 40
    inputs = mod.BuildInputs(
        harbor_url="https://example.invalid/fork",
        harbor_commit="a" * 40,
        harbor_wheel="harbor-0.1-py3-none-any.whl",
        rewardkit_wheel="harbor_rewardkit-0.1-py3-none-any.whl",
        bespokelabs_sandbox_wheel="bespokelabs_sandbox-0.2.0-py3-none-any.whl",
        requirements="r" * 16,
        bootstrap="b" * 16,
        source_commit="deadbeef",
        source_branch="main",
        built_at="2026-12-07T00:00:00Z",
        tag="repo:main",
    )
    args = inputs.build_args()
    assert (
        args["BESPOKELABS_SANDBOX_WHEEL"]
        == "bespokelabs_sandbox-0.2.0-py3-none-any.whl"
    )
    assert args["BESPOKELABS_SANDBOX_COMMIT"] == mod.BESPOKELABS_SANDBOX_COMMIT
    assert args["MULTI_AGENT_HARNESS_COMMIT"] == mod.MULTI_AGENT_HARNESS_COMMIT
    dockerfile = mod.DOCKERFILE.read_text()
    assert "BESPOKELABS_SANDBOX_WHEEL" in dockerfile
    assert "/opt/ge/multi-agent-harness" in dockerfile
    assert "ge-multi-agent-harness.pth" in dockerfile
    assert "/opt/ge/hub-runtime.tar" in dockerfile
    assert "HUB_UV_SHA256" in dockerfile


def test_ge_team_environment_preflight_surfaces_missing_packages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ge_core.harbor.team_environment import GeTeamEnvironment

    monkeypatch.setitem(sys.modules, "multi_agent_harness", None)
    monkeypatch.setitem(sys.modules, "multi_agent_harness.harbor", None)
    monkeypatch.setitem(sys.modules, "multi_agent_harness.harbor.environment", None)
    with pytest.raises(RuntimeError, match="multi-agent-harness"):
        GeTeamEnvironment.preflight()


def test_team_job_run_seconds_scales_by_all_serial_trials() -> None:
    """Multi-attempt team jobs run serially (at_once=1), so waves == trials."""
    from ge_core.gcp_batch.shape import phase_seconds, run_seconds, trial_count

    task = DeclaredTask(
        cpus=2,
        memory_mib=4096,
        task_cpus=2,
        task_memory_mib=4096,
        agent_sec=7200.0,
        verifier_sec=600.0,
    )
    job_config = {
        "agents": [{"name": TEAM_AGENT_NAME}],
        "tasks": [{"path": "bundle://a"}],
        "n_attempts": 4,
    }
    trials = trial_count(job_config)
    assert trials == 4
    expected = run_seconds(
        "agent", task, floor=14400, graded_in_place=True, waves=trials
    )
    single_wave = phase_seconds("agent", task, graded_in_place=True)
    assert expected == 4 * single_wave
