"""Unit tests for team runner wiring: LocalHarborRunner, GcpBatchRunner, sizing."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from ge_core.adapters.local_runner import LocalHarborRunner, UnsafeModelRoute
from ge_core.gcp_batch.manifest import BatchPhase, PhaseManifest, manifest_object
from ge_core.gcp_batch.shape import (
    DeclaredTask,
    declared_task,
    phase_seconds,
    sized_for,
    team_vm_resources,
)
from ge_core.gcp_batch.testing import Harness, batch_settings
from ge_core.harbor.team_environment import (
    TEAM_AGENT_IMPORT_PATH,
    TEAM_AGENT_NAME,
    TEAM_ENVIRONMENT_IMPORT_PATH,
)
from ge_core.ports.gateway_route import GatewayRuntime
from ge_core.ports.runner import JobSpec

BUILD_SCRIPT = (
    Path(__file__).resolve().parents[3] / "scripts" / "build_batch_runner_image.py"
)

#: Representative 2c/4G task with a 2 h agent timeout and 10 min verifier timeout.
TEAM_TASK_TOML = b"""
[agent]
timeout_sec = 7200.0
[verifier]
timeout_sec = 600.0
[environment]
cpus = 2
memory_mb = 4096
"""


def _load_build_script():
    """Dynamically load `scripts/build_batch_runner_image.py` for unit inspection."""
    spec = importlib.util.spec_from_file_location(
        "build_batch_runner_image_team", BUILD_SCRIPT
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


async def _launch_team_job(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    toml: bytes = TEAM_TASK_TOML,
    n_agents: int = 4,
    n_attempts: int = 1,
    runner_concurrency: int = 4,
    hub_cpus: int = 2,
    hub_memory_mb: int = 4096,
    base_machine_type: str = "e2-standard-4",
) -> tuple[Any, Any, Any]:
    """Submit a team job via `GcpBatchRunner` and return `(harness, handle, typed)`."""

    async def _fake_read(
        _storage: Any, _digest: str, _patterns: Any
    ) -> dict[str, bytes]:
        """Return *toml* as `task.toml` for every bundle digest."""
        return {"task.toml": toml}

    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files", _fake_read
    )
    settings = batch_settings(machine_type=base_machine_type)
    harness = Harness(tmp_path, settings=settings)
    harness.runner._n_concurrent_trials = runner_concurrency

    base_spec = harness.spec()
    team_spec = JobSpec(
        job_id=base_spec.job_id,
        harbor_job_config={
            "tasks": base_spec.harbor_job_config["tasks"],
            "agents": [
                {
                    "name": TEAM_AGENT_NAME,
                    "kwargs": {"harness": "codex", "orchestration": "lead"},
                }
            ],
            "n_attempts": n_attempts,
            "environment": {
                "kwargs": {
                    "n_agents": n_agents,
                    "hub_cpus": hub_cpus,
                    "hub_memory_mb": hub_memory_mb,
                }
            },
        },
        environment="gcpbatch",
        environment_kwargs=dict(base_spec.environment_kwargs),
        extra_env=dict(base_spec.extra_env),
        credential=base_spec.credential,
        litellm_key=base_spec.litellm_key,
    )
    handle = await harness.launch(team_spec)
    typed = await harness.runner.read_typed_handle(team_spec.job_id)
    assert typed is not None
    return harness, handle, typed


@pytest.mark.parametrize("strategy", ["fixed", "fixed-lead", "async", "role-relay"])
def test_local_runner_renders_team_job_with_ge_docker_and_single_concurrency(
    tmp_path: Path,
    strategy: str,
) -> None:
    """`LocalHarborRunner` wires `team-agent`, `GeTeamEnvironment`, and `at_once=1`."""
    runner = LocalHarborRunner(work_dir=tmp_path, n_concurrent_trials=4)
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={
            "agents": [
                {
                    "name": TEAM_AGENT_NAME,
                    "kwargs": {"harness": "codex", "orchestration": strategy},
                }
            ],
            "tasks": [{"path": str(tmp_path / "hello-team")}],
            "environment": {"kwargs": {"n_agents": 2, "backend": "docker"}},
        },
        environment="docker",
    )
    rendered = runner._render_config(spec)

    expected_agent = (
        "ge_core.harbor.role_relay_agent:RoleRelayTeamAgent"
        if strategy == "role-relay"
        else TEAM_AGENT_IMPORT_PATH
    )
    assert rendered["agents"][0]["import_path"] == expected_agent
    assert rendered["agents"][0]["kwargs"] == {
        "harness": "codex",
        "orchestration": strategy,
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
    """`LocalHarborRunner` refuses script-path orchestration kwargs on team jobs."""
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


def test_local_runner_keeps_mixed_job_on_default_environment(tmp_path: Path) -> None:
    """A mixed job is not refused and stays off `GeTeamEnvironment`; with no hub in
    it, each agent reaches the gateway itself."""
    runner = LocalHarborRunner(work_dir=tmp_path, n_concurrent_trials=4)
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
        gateway_runtime=GatewayRuntime(key="k", base_url="https://gw.example.net/v1"),
    )
    rendered = runner._render_config(spec)
    assert rendered["environment"].get("import_path") != TEAM_ENVIRONMENT_IMPORT_PATH
    assert rendered["n_concurrent_trials"] == 4
    for agent in rendered["agents"]:
        assert {"gw.example.net"} <= set(agent.get("extra_allowed_hosts", []))


async def test_gcp_batch_runner_team_job_scales_waves_by_all_serial_trials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 4-attempt team job budgets 4 serial waves on `GcpBatchRunner`."""
    harness, _handle, typed = await _launch_team_job(
        tmp_path,
        monkeypatch,
        n_agents=2,
        n_attempts=4,
        runner_concurrency=4,
    )
    task = declared_task(TEAM_TASK_TOML)
    one_wave = phase_seconds("agent", task, graded_in_place=True)
    [request] = harness.batch.requests
    assert typed.run_seconds["agent"] == 4 * one_wave
    assert request.max_run_seconds == 4 * one_wave


async def test_gcp_batch_runner_team_job_forces_at_once_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 4-attempt team job forces `at_once=1` on sizing and manifest concurrency."""
    small_task = b"""
[agent]
timeout_sec = 300.0
[verifier]
timeout_sec = 60.0
[environment]
cpus = 1
memory_mb = 1024
"""
    harness, _handle, typed = await _launch_team_job(
        tmp_path,
        monkeypatch,
        toml=small_task,
        n_agents=1,
        n_attempts=4,
        runner_concurrency=4,
        hub_cpus=1,
        hub_memory_mb=1024,
        base_machine_type="e2-standard-4",
    )
    [request] = harness.batch.requests
    # at_once=1 (alone=True): 1c/1G + 1c/1G hub + 2G reserve -> e2-standard-2.
    # At once=4 (alone=False, bug): sized_for clamps to base e2-standard-4.
    assert request.machine_type == "e2-standard-2"
    assert typed.machine_type == "e2-standard-2"
    raw_manifest = await harness.named.read(
        manifest_object(typed.job_id, BatchPhase.AGENT)
    )
    manifest = PhaseManifest.model_validate(json.loads(raw_manifest))
    assert manifest.n_concurrent_trials == 1


async def test_gcp_batch_runner_team_job_grades_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`GcpBatchRunner` grades team jobs in place with one AGENT manifest."""
    harness, _handle, typed = await _launch_team_job(
        tmp_path,
        monkeypatch,
        n_agents=2,
        n_attempts=1,
    )
    assert typed.graded_in_place is True
    assert typed.grader_machine_type is None
    raw_agent = await harness.named.read(
        manifest_object(typed.job_id, BatchPhase.AGENT)
    )
    agent_manifest = PhaseManifest.model_validate(json.loads(raw_agent))
    assert (
        agent_manifest.harbor_job_config.get("verifier", {}).get("disable") is not True
    )
    with pytest.raises(FileNotFoundError):
        await harness.named.read(manifest_object(typed.job_id, BatchPhase.GRADER))


async def test_gcp_batch_runner_team_job_sizes_vm_for_team_and_hub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`GcpBatchRunner` sizes k=4 (2c/4G) + 2c/4G hub team job to `e2-standard-16`."""
    harness, _handle, typed = await _launch_team_job(
        tmp_path,
        monkeypatch,
        n_agents=4,
        n_attempts=1,
        runner_concurrency=1,
        hub_cpus=2,
        hub_memory_mb=4096,
        base_machine_type="e2-standard-4",
    )
    [request] = harness.batch.requests
    # 4 * (2c/4G) + (2c/4G) = 10c/20G + 2G host reserve = 22G -> e2-standard-16.
    assert request.machine_type == "e2-standard-16"
    assert typed.machine_type == "e2-standard-16"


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
    """`team_vm_resources` + `sized_for` match the documented team sizing table."""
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
    """Build script and Dockerfile pin source-staged team packages and hub runtime."""
    mod = _load_build_script()
    assert len(mod.BESPOKELABS_SANDBOX_COMMIT) == 40
    assert len(mod.MULTI_AGENT_HARNESS_COMMIT) == 40
    inputs = mod.BuildInputs(
        harbor_url="https://example.invalid/fork",
        harbor_commit="a" * 40,
        harbor_wheel="harbor-0.1-py3-none-any.whl",
        rewardkit_wheel="harbor_rewardkit-0.1-py3-none-any.whl",
        requirements="r" * 16,
        bootstrap="b" * 16,
        source_commit="deadbeef",
        source_branch="main",
        built_at="2026-12-07T00:00:00Z",
        tag="repo:main",
    )
    args = inputs.build_args()
    assert "BESPOKELABS_SANDBOX_WHEEL" not in args
    assert args["BESPOKELABS_SANDBOX_COMMIT"] == mod.BESPOKELABS_SANDBOX_COMMIT
    assert args["MULTI_AGENT_HARNESS_COMMIT"] == mod.MULTI_AGENT_HARNESS_COMMIT
    dockerfile = mod.DOCKERFILE.read_text()
    assert "BESPOKELABS_SANDBOX_WHEEL" not in dockerfile
    assert "/opt/ge/bespokelabs-sandbox" in dockerfile
    assert "/opt/ge/multi-agent-harness" in dockerfile
    assert "ge-team-toolchain.pth" in dockerfile
    assert "/opt/ge/hub-runtime.tar" in dockerfile
    assert "HUB_UV_SHA256" in dockerfile


def test_ge_team_environment_preflight_surfaces_missing_packages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`GeTeamEnvironment.preflight()` raises when `multi-agent-harness` is absent."""
    from ge_core.harbor.team_environment import GeTeamEnvironment

    monkeypatch.setitem(sys.modules, "multi_agent_harness", None)
    monkeypatch.setitem(sys.modules, "multi_agent_harness.harbor", None)
    monkeypatch.setitem(sys.modules, "multi_agent_harness.harbor.environment", None)
    with pytest.raises(RuntimeError, match="multi-agent-harness"):
        GeTeamEnvironment.preflight()


def test_local_runner_forwards_source_build_kwargs_to_ge_team_environment(
    tmp_path: Path,
) -> None:
    """`LocalHarborRunner` forwards source-build settings to `GeTeamEnvironment`."""
    runner = LocalHarborRunner(
        work_dir=tmp_path,
        source_image_builds=True,
        source_build_images={"python:3.12": "us-east1-docker.pkg.dev/p/ge/py@sha256:1"},
        source_build_registry_hosts=("us-east1-docker.pkg.dev",),
        source_build_gcp_registry_host="us-east1-docker.pkg.dev",
    )
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={
            "agents": [{"name": TEAM_AGENT_NAME}],
            "tasks": [{"path": str(tmp_path / "team-src")}],
            "environment": {"kwargs": {"n_agents": 2}},
        },
        environment="docker",
    )
    rendered = runner._render_config(spec)
    env_kwargs = rendered["environment"]["kwargs"]
    assert rendered["environment"]["import_path"] == TEAM_ENVIRONMENT_IMPORT_PATH
    assert env_kwargs["backend"] == "ge-docker"
    assert env_kwargs["source_build_images"] == {
        "python:3.12": "us-east1-docker.pkg.dev/p/ge/py@sha256:1"
    }
    assert env_kwargs["source_build_gcp_registry_host"] == "us-east1-docker.pkg.dev"
    assert "source_build_state" in env_kwargs


async def test_ge_team_environment_runs_task_image_builder_before_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`GeTeamEnvironment.start()` builds `on_demand` images via `TaskImageBuilder`."""
    import types as pytypes

    from harbor.models.task.config import EnvironmentConfig
    from test_ge_docker_backend import _install_fake_bespokelabs

    from ge_core.harbor.team_environment import GeTeamEnvironment

    _install_fake_bespokelabs(monkeypatch)

    task_dir = tmp_path / "team-task"
    env_dir = task_dir / "environment"
    env_dir.mkdir(parents=True)
    (task_dir / "task.toml").write_text(
        '[metadata.ge]\nimage_policy = "on_demand"\n'
        '[metadata.ge.build_network]\nmode = "allowlist"\n'
        'allowed_hosts = ["pypi.org"]\n'
    )
    (env_dir / "Dockerfile").write_text("FROM scratch\n")

    events: list[tuple[str, Any]] = []

    class _FakeTeamEnv:
        """Fake upstream TeamEnvironment tracking hub/agent configs and start/stop."""

        def __init__(
            self,
            *,
            environment_dir: Path,
            task_env_config: EnvironmentConfig,
            trial_paths: Any,
            **kwargs: Any,
        ) -> None:
            """Store init kwargs and deep-copied member configs like upstream."""
            self.environment_dir = environment_dir
            self.task_env_config = task_env_config
            self.trial_paths = trial_paths
            self.init_kwargs = kwargs
            self.hub = pytypes.SimpleNamespace(
                task_env_config=task_env_config.model_copy(deep=True)
            )
            self.agents = {
                "agent-1": pytypes.SimpleNamespace(
                    task_env_config=task_env_config.model_copy(deep=True)
                ),
                "agent-2": pytypes.SimpleNamespace(
                    task_env_config=task_env_config.model_copy(deep=True)
                ),
            }

        async def start(self, force_build: bool) -> None:
            """Record start call and effective hub/agent docker_image values."""
            events.append(
                (
                    "start",
                    force_build,
                    self.task_env_config.docker_image,
                    self.hub.task_env_config.docker_image,
                    self.agents["agent-1"].task_env_config.docker_image,
                    self.agents["agent-2"].task_env_config.docker_image,
                )
            )

        async def stop(self, delete: bool) -> None:
            """Record stop call."""
            events.append(("stop", delete))

    fake_mah = pytypes.ModuleType("multi_agent_harness")
    fake_harbor = pytypes.ModuleType("multi_agent_harness.harbor")
    fake_env = pytypes.ModuleType("multi_agent_harness.harbor.environment")
    fake_env.TeamEnvironment = _FakeTeamEnv  # type: ignore[attr-defined]
    for name, module in (
        ("multi_agent_harness", fake_mah),
        ("multi_agent_harness.harbor", fake_harbor),
        ("multi_agent_harness.harbor.environment", fake_env),
    ):
        monkeypatch.setitem(sys.modules, name, module)

    class _FakeBuilder:
        """Fake TaskImageBuilder recording build and close."""

        async def build(self, clock: float) -> dict[str, str]:
            """Return a built main image reference."""
            events.append(("build", clock))
            return {"main": "sha256:built-isolated-main"}

        async def close(self) -> None:
            """Record builder close."""
            events.append(("close", True))

    async def _fake_make_builder(*_args: Any, **_kwargs: Any) -> _FakeBuilder:
        """Return `_FakeBuilder`."""
        return _FakeBuilder()

    monkeypatch.setattr(
        "ge_core.harbor.image_build.make_task_image_builder", _fake_make_builder
    )
    trial_dir = tmp_path / "trial"
    trial_dir.mkdir()
    env = GeTeamEnvironment(
        environment_dir=env_dir,
        task_env_config=EnvironmentConfig(),
        trial_paths=pytypes.SimpleNamespace(trial_dir=trial_dir),
        n_agents=2,
        source_build_state=str(tmp_path / "state"),
        source_build_images={"scratch": "scratch"},
    )
    await env.start(force_build=True)
    await env.stop(delete=True)
    assert events[0][0] == "build"
    assert events[1] == (
        "start",
        False,
        "sha256:built-isolated-main",
        "sha256:built-isolated-main",
        "sha256:built-isolated-main",
        "sha256:built-isolated-main",
    )
    assert ("stop", True) in events
    assert ("close", True) in events


async def test_ge_team_environment_wraps_separate_verifier_for_on_demand_source_build(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Separate verifier mode wraps `SandboxMember` for isolated `on_demand` builds."""
    import types as pytypes

    from harbor.models.task.config import EnvironmentConfig
    from test_ge_docker_backend import _install_fake_bespokelabs

    from ge_core.harbor.team_environment import GeTeamEnvironment

    _install_fake_bespokelabs(monkeypatch)

    task_dir = tmp_path / "team-verifier-task"
    (task_dir / "environment").mkdir(parents=True)
    (task_dir / "environment" / "Dockerfile").write_text("FROM scratch\n")
    tests_dir = task_dir / "tests"
    tests_dir.mkdir(parents=True)
    (tests_dir / "Dockerfile").write_text("FROM scratch\n")
    (task_dir / "task.toml").write_text(
        '[metadata.ge]\nimage_policy = "on_demand"\n'
        '[metadata.ge.build_network]\nmode = "allowlist"\n'
        'allowed_hosts = ["pypi.org"]\n'
        '[verifier]\nenvironment_mode = "separate"\n'
    )

    events: list[tuple[str, Any]] = []

    class _FakeSandboxMember:
        """Fake upstream SandboxMember rejecting unexpected team/source kwargs."""

        def __init__(
            self,
            *,
            environment_dir: Path,
            task_env_config: EnvironmentConfig,
            trial_paths: Any,
            session_id: str,
            backend: str,
        ) -> None:
            """Store member config."""
            self.environment_dir = environment_dir
            self.task_env_config = task_env_config
            self.trial_paths = trial_paths
            self.session_id = session_id
            self.backend = backend

        async def start(self, force_build: bool) -> None:
            """Record start call and effective docker_image."""
            events.append(("start", force_build, self.task_env_config.docker_image))

        async def stop(self, delete: bool) -> None:
            """Record stop call."""
            events.append(("stop", delete))

    class _FakeTeamEnv:
        """Fake upstream TeamEnvironment returning SandboxMember for verifier mode."""

        def __new__(cls, *args: Any, **kwargs: Any) -> Any:
            """Mirror upstream separate-verifier dispatch."""
            if kwargs.get("environment_dir") == tests_dir:
                filtered = {
                    k: v
                    for k, v in kwargs.items()
                    if k not in {"n_agents", "hub_size_at"}
                }
                return _FakeSandboxMember(*args, **filtered)
            return super().__new__(cls)

    fake_mah = pytypes.ModuleType("multi_agent_harness")
    fake_harbor = pytypes.ModuleType("multi_agent_harness.harbor")
    fake_env = pytypes.ModuleType("multi_agent_harness.harbor.environment")
    fake_env.TeamEnvironment = _FakeTeamEnv  # type: ignore[attr-defined]
    fake_env.SandboxMember = _FakeSandboxMember  # type: ignore[attr-defined]
    fake_env.TEAM_KWARGS = {"n_agents", "hub_size_at"}  # type: ignore[attr-defined]
    fake_env.is_separate_verifier = (  # type: ignore[attr-defined]
        lambda env_dir, sid: (
            "__verifier__" in str(sid or "") or Path(str(env_dir or "")).name == "tests"
        )
    )
    for name, module in (
        ("multi_agent_harness", fake_mah),
        ("multi_agent_harness.harbor", fake_harbor),
        ("multi_agent_harness.harbor.environment", fake_env),
    ):
        monkeypatch.setitem(sys.modules, name, module)

    class _FakeBuilder:
        """Fake TaskImageBuilder recording role and returning built verifier image."""

        def __init__(self, role: str) -> None:
            """Store role."""
            self._role = role

        async def build(self, clock: float) -> dict[str, str]:
            """Return built verifier image."""
            events.append(("build", self._role, clock))
            return {"main": "sha256:built-isolated-tests"}

        async def close(self) -> None:
            """Record builder close."""
            events.append(("close", True))

    async def _fake_make_builder(
        _cls: Any, _sources: Any, role: str, *_args: Any, **_kwargs: Any
    ) -> _FakeBuilder:
        """Return `_FakeBuilder` for *role*."""
        return _FakeBuilder(role)

    monkeypatch.setattr(
        "ge_core.harbor.image_build.make_task_image_builder", _fake_make_builder
    )
    trial_dir = tmp_path / "trial"
    trial_dir.mkdir()
    env = GeTeamEnvironment(
        environment_dir=tests_dir,
        session_id="trial__verifier__tests",
        task_env_config=EnvironmentConfig(),
        trial_paths=pytypes.SimpleNamespace(trial_dir=trial_dir),
        n_agents=2,
        source_build_state=str(tmp_path / "state"),
        source_build_images={"scratch": "scratch"},
    )
    assert isinstance(env, _FakeSandboxMember)
    await env.start(force_build=True)
    await env.stop(delete=True)
    assert events[0][:2] == ("build", "tests")
    assert events[1] == ("start", False, "sha256:built-isolated-tests")
    assert ("stop", True) in events
    assert ("close", True) in events


def test_team_vm_resources_includes_larger_in_place_verifier_requirement() -> None:
    """A team task with a larger in-place verifier sizes at least to it."""
    task = DeclaredTask(
        cpus=16,
        memory_mib=65536,
        task_cpus=1,
        task_memory_mib=1024,
        grader_cpus=16,
        grader_memory_mib=65536,
    )
    cpus, mem = team_vm_resources(task, n_agents=2)
    assert cpus >= 16
    assert mem >= 65536
    assert sized_for(
        "n2-standard-4", cpus, mem, at_once=1, declared=True, reserve=True
    ) in {
        "n2-standard-32",
        "n2-highmem-16",
    }


def test_ge_team_environment_unwraps_policy_resolution_from_upstream_methods(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`agent_policy` and `hub_policy` unwrap Harbor 0.28 `PolicyResolution` objects."""
    import types as pytypes

    from harbor.models.task.config import NetworkMode, NetworkPolicy
    from harbor.trial.network_policy import PolicyResolution
    from test_ge_docker_backend import _install_fake_bespokelabs

    from ge_core.harbor.team_environment import GeTeamEnvironment

    _install_fake_bespokelabs(monkeypatch)

    class _FakeTeamEnv:
        """Stub returning Harbor 0.28 PolicyResolution from agent_policy/hub_policy."""

        def __init__(self, **_kwargs: Any) -> None:
            """Accept arbitrary kwargs."""
            return

        def agent_policy(self, policy: NetworkPolicy, name: str | None = None) -> Any:
            """Return a wrapped PolicyResolution like upstream with_hosts on 0.28."""
            del name
            return PolicyResolution(policy)

        def hub_policy(self, policy: NetworkPolicy) -> Any:
            """Return a wrapped PolicyResolution like upstream with_hosts on 0.28."""
            return PolicyResolution(policy)

    fake_mah = pytypes.ModuleType("multi_agent_harness")
    fake_harbor = pytypes.ModuleType("multi_agent_harness.harbor")
    fake_env = pytypes.ModuleType("multi_agent_harness.harbor.environment")
    fake_env.TeamEnvironment = _FakeTeamEnv  # type: ignore[attr-defined]
    for name, module in (
        ("multi_agent_harness", fake_mah),
        ("multi_agent_harness.harbor", fake_harbor),
        ("multi_agent_harness.harbor.environment", fake_env),
    ):
        monkeypatch.setitem(sys.modules, name, module)

    env: Any = GeTeamEnvironment(n_agents=2)
    pol = NetworkPolicy(network_mode=NetworkMode.ALLOWLIST, allowed_hosts=["hub.local"])
    assert env.agent_policy(pol, "agent-1") == pol
    assert env.hub_policy(pol) == pol


def test_local_runner_forwards_frozen_images_to_ge_team_environment(
    tmp_path: Path,
) -> None:
    """`LocalHarborRunner` forwards frozen mirror aliases to `GeTeamEnvironment`."""
    orig = "ghcr.io/org/team@sha256:" + "a" * 64
    mirror = "us-east1-docker.pkg.dev/p/ge/team@sha256:" + "b" * 64
    runner = LocalHarborRunner(work_dir=tmp_path)
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={
            "agents": [{"name": TEAM_AGENT_NAME}],
            "tasks": [{"path": str(tmp_path / "team-prebuilt")}],
            "environment": {"kwargs": {"n_agents": 2}},
        },
        environment="docker",
        environment_kwargs={"images": {orig: mirror}},
    )
    rendered = runner._render_config(spec)
    assert rendered["environment"]["import_path"] == TEAM_ENVIRONMENT_IMPORT_PATH
    assert rendered["environment"]["kwargs"]["frozen_images"] == {orig: mirror}


async def test_ge_team_environment_resolves_frozen_images_for_hub_agents_and_verifier(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`GeTeamEnvironment.start()` rewrites frozen image aliases on all members."""
    import types as pytypes

    from harbor.models.task.config import EnvironmentConfig
    from test_ge_docker_backend import _install_fake_bespokelabs

    from ge_core.harbor.team_environment import GeTeamEnvironment

    _install_fake_bespokelabs(monkeypatch)

    orig = "ghcr.io/org/team@sha256:" + "a" * 64
    mirror = "us-east1-docker.pkg.dev/p/ge/team@sha256:" + "b" * 64
    task_dir = tmp_path / "prebuilt-team"
    env_dir = task_dir / "environment"
    tests_dir = task_dir / "tests"
    env_dir.mkdir(parents=True)
    tests_dir.mkdir(parents=True)

    seen_starts: list[tuple[str, ...]] = []

    class _FakeSandboxMember:
        """Fake upstream SandboxMember for separate verifier mode."""

        def __init__(
            self,
            *,
            environment_dir: Path,
            task_env_config: EnvironmentConfig,
            session_id: str,
            backend: str,
        ) -> None:
            """Store config."""
            self.environment_dir = environment_dir
            self.task_env_config = task_env_config
            self.session_id = session_id
            self.backend = backend

        async def start(self, force_build: bool) -> None:
            """Record effective docker_image at verifier start."""
            del force_build
            seen_starts.append(("verifier", str(self.task_env_config.docker_image)))

    class _FakeTeamEnv:
        """Fake upstream TeamEnvironment with hub and two agents."""

        def __init__(
            self,
            *,
            environment_dir: Path,
            task_env_config: EnvironmentConfig,
            **kwargs: Any,
        ) -> None:
            """Store config and member copies."""
            del kwargs
            self.environment_dir = environment_dir
            self.task_env_config = task_env_config
            self.hub = pytypes.SimpleNamespace(
                task_env_config=task_env_config.model_copy(deep=True)
            )
            self.agents = {
                "agent-1": pytypes.SimpleNamespace(
                    task_env_config=task_env_config.model_copy(deep=True)
                ),
                "agent-2": pytypes.SimpleNamespace(
                    task_env_config=task_env_config.model_copy(deep=True)
                ),
            }

        async def start(self, force_build: bool) -> None:
            """Record effective docker_image across env, hub, and agents."""
            del force_build
            seen_starts.append(
                (
                    "team",
                    str(self.task_env_config.docker_image),
                    str(self.hub.task_env_config.docker_image),
                    str(self.agents["agent-1"].task_env_config.docker_image),
                    str(self.agents["agent-2"].task_env_config.docker_image),
                )
            )

    fake_mah = pytypes.ModuleType("multi_agent_harness")
    fake_harbor = pytypes.ModuleType("multi_agent_harness.harbor")
    fake_env = pytypes.ModuleType("multi_agent_harness.harbor.environment")
    fake_env.TeamEnvironment = _FakeTeamEnv  # type: ignore[attr-defined]
    fake_env.SandboxMember = _FakeSandboxMember  # type: ignore[attr-defined]
    fake_env.TEAM_KWARGS = {"n_agents", "hub_size_at"}  # type: ignore[attr-defined]
    fake_env.is_separate_verifier = (  # type: ignore[attr-defined]
        lambda d, sid: (
            "__verifier__" in str(sid or "") or Path(str(d or "")).name == "tests"
        )
    )
    for name, module in (
        ("multi_agent_harness", fake_mah),
        ("multi_agent_harness.harbor", fake_harbor),
        ("multi_agent_harness.harbor.environment", fake_env),
    ):
        monkeypatch.setitem(sys.modules, name, module)

    team_env = GeTeamEnvironment(
        environment_dir=env_dir,
        task_env_config=EnvironmentConfig(docker_image=orig),
        n_agents=2,
        frozen_images={orig: mirror},
    )
    await team_env.start(force_build=False)

    verifier_env = GeTeamEnvironment(
        environment_dir=tests_dir,
        session_id="trial__verifier__tests",
        task_env_config=EnvironmentConfig(docker_image=orig),
        n_agents=2,
        frozen_images={orig: mirror},
    )
    await verifier_env.start(force_build=False)

    assert seen_starts == [
        ("team", mirror, mirror, mirror, mirror),
        ("verifier", mirror),
    ]


def test_prime_docker_nft_tables_uses_unique_name_and_skips_rm_on_create_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`_prime_docker_nft_tables` uses unique names and only removes created nets."""
    import importlib.util
    import types as pytypes

    script_path = (
        Path(__file__).resolve().parents[3]
        / "scripts"
        / "verify_team_docker_isolation.py"
    )
    spec = importlib.util.spec_from_file_location(
        "verify_team_docker_isolation", script_path
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "verify_team_docker_isolation", mod)
    spec.loader.exec_module(mod)

    calls: list[list[str]] = []

    def _ok_run(cmd: list[str], **_kw: Any) -> Any:
        """Record docker invocations and report success."""
        calls.append(list(cmd))
        return pytypes.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(mod.subprocess, "run", _ok_run)
    mod._prime_docker_nft_tables("ge-minimal:0.1.0")
    mod._prime_docker_nft_tables("ge-minimal:0.1.0")

    creates = [c for c in calls if c[:3] == ["docker", "network", "create"]]
    rms = [c for c in calls if c[:3] == ["docker", "network", "rm"]]
    assert len(creates) == 2
    assert len(rms) == 2
    name1, name2 = creates[0][-1], creates[1][-1]
    assert name1.startswith("ge-team-nft-prime-")
    assert name2.startswith("ge-team-nft-prime-")
    assert name1 != name2
    assert rms[0][-1] == name1
    assert rms[1][-1] == name2

    calls.clear()

    def _fail_create(cmd: list[str], **_kw: Any) -> Any:
        """Fail network creation so rm must not delete a pre-existing network."""
        calls.append(list(cmd))
        rc = 1 if cmd[:3] == ["docker", "network", "create"] else 0
        return pytypes.SimpleNamespace(returncode=rc, stdout="", stderr="exists")

    monkeypatch.setattr(mod.subprocess, "run", _fail_create)
    mod._prime_docker_nft_tables("ge-minimal:0.1.0")
    assert len(calls) == 1
    assert calls[0][:3] == ["docker", "network", "create"]
    err = capsys.readouterr().err
    assert "failed to create nft prime network" in err
    assert "exists" in err


@pytest.mark.parametrize(
    ("inner_harness", "protocol", "harbor_model", "gateway_model"),
    [
        (
            "codex",
            "openai_compatible",
            "openai/openrouter/inclusionai/ling-3.0-flash-fin:free",
            "openrouter/inclusionai/ling-3.0-flash-fin:free",
        ),
        (
            "claude-code",
            "anthropic_compatible",
            "openrouter/inclusionai/ling-3.0-flash-fin:free",
            "openrouter/inclusionai/ling-3.0-flash-fin:free",
        ),
    ],
)
def test_local_runner_writes_hub_only_gateway_file_for_team_job(
    tmp_path: Path,
    inner_harness: str,
    protocol: str,
    harbor_model: str,
    gateway_model: str,
) -> None:
    """Team gateway runs keep the gateway key out of agent/child env and job.yaml."""
    import stat

    from ge_core.harbor.provider_support import gateway_channel_for
    from ge_core.ports.gateway_route import GatewayProtocol, GatewayRuntime

    sentinel = "sk-ge-team-hub-only-sentinel-9876543210"
    runner = LocalHarborRunner(work_dir=tmp_path)
    channel = gateway_channel_for(inner_harness)
    job_id = uuid4()
    job_dir = runner.job_dir(job_id)
    job_dir.mkdir(parents=True)
    spec = JobSpec(
        job_id=job_id,
        harbor_job_config={
            "agents": [
                {
                    "name": TEAM_AGENT_NAME,
                    "model_name": harbor_model,
                    "kwargs": {"harness": inner_harness, "orchestration": "fixed"},
                }
            ],
            "gateway_channel": channel.as_mapping(),
            "tasks": [{"path": str(tmp_path / "hello-team")}],
            "environment": {
                "kwargs": {"n_agents": 2, "budget_usd": 1.25, "agent_budget_usd": 0.5}
            },
        },
        environment="docker",
        gateway_runtime=GatewayRuntime(
            key=sentinel,
            base_url="https://gateway.test",
            protocol=GatewayProtocol(protocol),
            budget_usd=1.25,
            agent_budget_usd=0.5,
            model_pricing={"input": 0.0, "output": 0.0},
        ),
    )

    rendered = runner._render_config(spec)
    agent_ch, verifier_ch = runner._credential_channels(spec, job_dir)
    child_env = runner._child_env(spec, job_dir)

    assert sentinel not in json.dumps(rendered)
    assert sentinel not in json.dumps(agent_ch.to_payload())
    assert sentinel not in json.dumps(verifier_ch.to_payload())
    assert sentinel not in json.dumps(child_env)
    assert "extra_allowed_hosts" not in rendered["agents"][0]
    assert "OPENAI_API_KEY" not in agent_ch.env
    assert "ANTHROPIC_API_KEY" not in agent_ch.env
    assert "GEMINI_API_KEY" not in agent_ch.env

    from ge_core.gcp_batch.manifest import SecretPayload

    rt = SecretPayload.model_validate_json(
        SecretPayload(gateway_runtime=spec.gateway_runtime).model_dump_json()
    ).gateway_runtime
    assert rt is not None
    assert rt.budget_usd == 1.25
    assert rt.agent_budget_usd == 0.5
    assert rt.model_pricing == {"input": 0.0, "output": 0.0}

    gw_path = Path(rendered["environment"]["kwargs"]["ge_gateway_file"])
    assert gw_path.is_file()
    assert stat.S_IMODE(gw_path.stat().st_mode) == 0o600
    payload = json.loads(gw_path.read_text(encoding="utf-8"))
    assert payload["key"] == sentinel
    assert payload["base_url"] == "https://gateway.test"
    assert payload["model"] == gateway_model
    assert payload["budget_usd"] == 1.25
    assert payload["agent_budget_usd"] == 0.5
    assert payload["model_pricing"] == {"input": 0.0, "output": 0.0}


async def test_ge_team_environment_bridges_gateway_file_without_os_environ(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`GeTeamEnvironment` feeds hub proxy via ContextVar without os.environ writes."""
    import os
    import types as pytypes

    from harbor.models.task.config import EnvironmentConfig
    from test_ge_docker_backend import _install_fake_bespokelabs

    from ge_core.harbor.team_environment import GeTeamEnvironment

    _install_fake_bespokelabs(monkeypatch)
    sentinel = "sk-ge-team-contextvar-sentinel-11223344"
    gw_file = tmp_path / "team-gateway.json"
    gw_file.write_text(
        json.dumps(
            {
                "key": sentinel,
                "base_url": "https://gateway.test",
                "model": "openrouter/inclusionai/ling-3.0-flash-fin:free",
                "budget_usd": 0.25,
                "agent_budget_usd": 0.1,
                "model_pricing": {"input": 0.0, "output": 0.0},
            }
        ),
        encoding="utf-8",
    )
    os.chmod(gw_file, 0o600)

    observed: dict[str, Any] = {"uploads": {}, "root_cmds": []}

    class _FakeUpstreamObj:
        """Minimal upstream descriptor returned by `_fake_resolve`."""

        def __init__(self, mode: str, urls: dict[str, str], keys: dict[str, str]):
            """Store resolved mode, URLs, and API keys."""
            self.mode = mode
            self.urls = urls
            self.keys = keys
            self.secrets = list(keys.values())
            self.hosts = ["gateway.test"]
            self.probe_urls = list(urls.values())
            self.agent_hosts: list[str] = []
            self.claude_subscription = False
            self.model_map = None
            self.logins: list[bytes] = []

        def proxy_env(self) -> dict[str, str]:
            """Return OpenAI key and upstream env values for the hub proxy."""
            return {
                "OPENAI_API_KEY": self.keys.get("openai", ""),
                "PROXY_OPENAI_UPSTREAM": self.urls.get("openai", ""),
            }

    def _fake_resolve(
        mode: str, environ: Any, session_id: str, harness: Any = None
    ) -> _FakeUpstreamObj:
        """Record resolved keys from *environ* and build a `_FakeUpstreamObj`."""
        del session_id, harness
        observed["os_environ_has_sentinel"] = sentinel in os.environ.values()
        observed["resolve_mode"] = mode
        observed["resolve_openai_key"] = environ.get("OPENAI_API_KEY")
        observed["resolve_anthropic_key"] = environ.get("ANTHROPIC_API_KEY")
        keys = {
            p: environ[k]
            for p, k in (
                ("openai", "OPENAI_API_KEY"),
                ("anthropic", "ANTHROPIC_API_KEY"),
                ("gemini", "GEMINI_API_KEY"),
            )
            if environ.get(k)
        }
        return _FakeUpstreamObj("custom", {p: mode for p in keys}, keys)

    class _FakeHub:
        """Minimal hub container stub recording uploaded files and root commands."""

        def __init__(self) -> None:
            """Initialize default task environment config."""
            self.task_env_config = EnvironmentConfig()

        async def upload_bytes(self, data: bytes, path: str) -> None:
            """Capture uploaded bytes keyed by target path."""
            observed["uploads"][path] = data

        async def check(self, cmd: str, what: str, timeout: int = 60) -> str:
            """Record executed root command text."""
            del what, timeout
            observed["root_cmds"].append(cmd)
            return ""

    class _FakeTeamEnv:
        """Minimal upstream `TeamEnvironment` stub for ContextVar bridge tests."""

        def __init__(
            self,
            *,
            model_upstream: str = "direct",
            budget_usd: float = 5.0,
            agent_budget_usd: float | None = None,
            **kwargs: Any,
        ) -> None:
            """Record init args and attach `_FakeHub`."""
            observed["init_model_upstream"] = model_upstream
            observed["init_budget_usd"] = budget_usd
            observed["init_agent_budget_usd"] = agent_budget_usd
            self.model_upstream = model_upstream
            self.budget_usd = budget_usd
            self.agent_budget_usd = agent_budget_usd
            self.service_limits: dict[str, str] = {}
            self.hub = _FakeHub()
            self.agents: dict[str, Any] = {}
            self.task_env_config = EnvironmentConfig()
            self.init_kwargs = kwargs

        async def start(self, force_build: bool) -> None:
            """Resolve upstream from hooked module and start services."""
            del force_build
            import multi_agent_harness.harbor.upstream as up_mod

            self._upstream = up_mod.resolve(
                self.model_upstream, os.environ, "sess-1", harness={"codex"}
            )
            await self._start_services()

        async def _start_services(self) -> None:
            """Snapshot service limits observed at hub service start."""
            observed["service_limits_at_start"] = dict(self.service_limits)

    fake_mah = pytypes.ModuleType("multi_agent_harness")
    fake_harbor = pytypes.ModuleType("multi_agent_harness.harbor")
    fake_env = pytypes.ModuleType("multi_agent_harness.harbor.environment")
    fake_up = pytypes.ModuleType("multi_agent_harness.harbor.upstream")
    fake_proxy = pytypes.ModuleType("multi_agent_harness.proxy")
    fake_metering = pytypes.ModuleType("multi_agent_harness.proxy.metering")
    fake_env.TeamEnvironment = _FakeTeamEnv  # type: ignore[attr-defined]
    fake_env.SECRET_DIR = "/run/multi-agent-harness"  # type: ignore[attr-defined]
    fake_env.STATE_DIR = "/var/lib/multi-agent-harness"  # type: ignore[attr-defined]
    fake_up.resolve = _fake_resolve  # type: ignore[attr-defined]

    class _FakePricing:
        """Minimal upstream `Pricing` stub exposing a base pricing table."""

        @staticmethod
        def load(_path: Any = None) -> Any:
            """Return a small base pricing table for overlay tests."""
            return pytypes.SimpleNamespace(
                table={
                    "openai": {
                        "gpt-5.4": {
                            "input": 2.5,
                            "output": 15.0,
                            "cache_write_1h": 6.0,
                        }
                    },
                    "anthropic": {},
                    "gemini": {},
                }
            )

    fake_metering.Pricing = _FakePricing  # type: ignore[attr-defined]
    for name, module in (
        ("multi_agent_harness", fake_mah),
        ("multi_agent_harness.harbor", fake_harbor),
        ("multi_agent_harness.harbor.environment", fake_env),
        ("multi_agent_harness.harbor.upstream", fake_up),
        ("multi_agent_harness.proxy", fake_proxy),
        ("multi_agent_harness.proxy.metering", fake_metering),
    ):
        monkeypatch.setitem(sys.modules, name, module)

    env: Any = GeTeamEnvironment(n_agents=2, ge_gateway_file=str(gw_file))
    # Multi-trial jobs construct one environment per trial; discard_secrets wipes it.
    assert gw_file.exists()
    env_trial_2: Any = GeTeamEnvironment(n_agents=2, ge_gateway_file=str(gw_file))
    assert env_trial_2 is not None
    assert observed["init_model_upstream"] == "https://gateway.test"
    assert observed["init_budget_usd"] == 0.25
    assert observed["init_agent_budget_usd"] == 0.1
    assert sentinel not in os.environ.values()

    await env.start(force_build=False)

    assert observed["os_environ_has_sentinel"] is False
    assert sentinel not in os.environ.values()
    assert observed["resolve_openai_key"] == sentinel
    assert observed["resolve_anthropic_key"] == sentinel
    pricing_path = "/var/lib/multi-agent-harness/pricing.json"
    assert pricing_path in observed["uploads"]
    merged_pricing = json.loads(observed["uploads"][pricing_path].decode("utf-8"))
    assert merged_pricing["openai"]["ling-3.0-flash-fin:free"] == {
        "input": 0.0,
        "output": 0.0,
    }
    assert merged_pricing["anthropic"]["ling-3.0-flash-fin:free"] == {
        "input": 0.0,
        "output": 0.0,
    }
    assert observed["service_limits_at_start"].get("PROXY_PRICING") == pricing_path
    assert any(
        "chown 0:0" in cmd and "chmod 600" in cmd for cmd in observed["root_cmds"]
    )
    from ge_core.harbor.team_environment import _merged_proxy_pricing

    paid_overlay = _merged_proxy_pricing(
        "openrouter/openai/gpt-5.4", {"input": 3.0, "output": 16.0}
    )
    assert paid_overlay["openai"]["gpt-5.4"] == {
        "input": 3.0,
        "output": 16.0,
        "cache_write_1h": 6.0,
    }


def test_local_runner_default_team_harness_includes_codex_setup_hosts(
    tmp_path: Path,
) -> None:
    """Omitting `kwargs.harness` on `team-agent` still adds Codex setup hosts."""
    from ge_core.ports.gateway_route import GatewayProtocol, GatewayRuntime

    runner = LocalHarborRunner(tmp_path / "work")
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={
            "agents": [
                {
                    "name": "team-agent",
                    "model_name": "openai/openrouter/openai/gpt-5.4",
                    "kwargs": {"orchestration": "fixed"},
                }
            ],
            "environment": {"type": "docker", "kwargs": {"n_agents": 2}},
            "tasks": [{"path": str(tmp_path / "task")}],
        },
        gateway_runtime=GatewayRuntime(
            key="sk-ge-team-default-harness-key",
            base_url="https://gateway.test",
            protocol=GatewayProtocol.OPENAI_COMPATIBLE,
        ),
    )
    rendered = runner._render_config(spec)
    env_hosts = set(rendered["environment"].get("extra_allowed_hosts") or ())
    assert {"registry.npmjs.org"} <= env_hosts
    agent_hosts = set(rendered["agents"][0].get("extra_allowed_hosts") or ())
    assert "gateway.test" not in agent_hosts
