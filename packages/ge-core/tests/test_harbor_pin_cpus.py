"""Pin for harbor-patches#116, read from the installed Harbor, so a fork that stops
pinning main to its cores or lets two starts share them fails at the pin move."""

from __future__ import annotations

import asyncio
import fcntl
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml
from harbor.environments.docker import docker as docker_module
from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths

from ge_core.harbor.guarded_environment import (
    CONTAINER_CPUS_ENV,
    GuardedDockerEnvironment,
)
from ge_core.harbor.pinned_environment import PinnedDockerEnvironment
from ge_core.harbor.source_environment import SourceDockerEnvironment

ENVIRONMENTS = [
    pytest.param(environment, id=environment.__name__)
    for environment in (
        GuardedDockerEnvironment,
        PinnedDockerEnvironment,
        SourceDockerEnvironment,
    )
]


def _faked_environment(
    environment: type[docker_module.DockerEnvironment],
    tmp_path: Path,
    session: str,
    config: dict[str, Any],
) -> Any:
    """A GE environment on a faked 12-CPU engine, with every start step stubbed except
    the core pick and Compose, which each test fakes itself."""
    paths = TrialPaths(tmp_path / session)
    paths.mkdir()
    env = environment(
        environment_dir=tmp_path,
        environment_name="pin",
        session_id=session,
        trial_paths=paths,
        task_env_config=EnvironmentConfig.model_validate(config),
    )
    env._engine_output = AsyncMock(return_value="12")
    env._validate_daemon_mode = MagicMock()
    for step in (
        "_validate_image_os",
        "_wait_until_compose_exec_ready",
        "_apply_egress_control_bypass",
        "ensure_dirs",
        "_upload_environment_dir_after_start",
    ):
        setattr(env, step, AsyncMock())
    return env


@pytest.mark.parametrize("environment", ENVIRONMENTS)
@pytest.mark.parametrize(
    ("vm_cpus", "pinned"),
    [(None, (4.0, "2-5")), ("2", (2.0, "2-3"))],
    ids=["task", "vm"],
)
async def test_the_pin_pins_main_to_the_cpus_ge_gives_it(
    environment: type[docker_module.DockerEnvironment],
    vm_cpus: str | None,
    pinned: tuple[float, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every GE Docker environment writes a `cpuset` into main's Compose override, as
    wide as GE's quota (the task's `cpus`, or the VM's when lower), on free cores."""
    monkeypatch.setattr(docker_module, "CPUSET_LOCK_PATH", tmp_path / "cpuset.lock")
    if vm_cpus is None:
        monkeypatch.delenv(CONTAINER_CPUS_ENV, raising=False)
    else:
        monkeypatch.setenv(CONTAINER_CPUS_ENV, vm_cpus)
    config = {"docker_image": "ubuntu:24.04", "cpus": 4, "pin_cpus": True}
    started = _faked_environment(environment, tmp_path, "pin", config)
    # An 8-CPU engine with one container already on cores 0-1.
    started._engine_output = AsyncMock(return_value="8")
    started._pinned_cpusets = AsyncMock(return_value=["0-1"])

    async with started._cpus_pinned(started._cpus_to_pin()):
        override = started._resources_compose_path
        assert override in started._docker_compose_paths
        main = yaml.safe_load(override.read_text())["services"]["main"]
    started._cleanup_resources_compose_file()

    assert (main["cpus"], main["cpuset"]) == pinned


@pytest.mark.parametrize("environment", ENVIRONMENTS)
async def test_the_pick_skips_the_cores_the_engine_reports_held(
    environment: type[docker_module.DockerEnvironment],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Harbor asks the engine for each running container's cpuset, an unpinned one
    holding none, and pins main around the cores they hold."""
    monkeypatch.setattr(docker_module, "CPUSET_LOCK_PATH", tmp_path / "cpuset.lock")
    monkeypatch.delenv(CONTAINER_CPUS_ENV, raising=False)
    config = {"docker_image": "ubuntu:24.04", "cpus": 4, "pin_cpus": True}
    env = _faked_environment(environment, tmp_path, "inspect", config)
    held = {"a1": "0-1", "b2": "", "c3": "2-3"}

    async def engine(*args: str, **kwargs: Any) -> str:
        """Fake engine CLI: 12 CPUs, and `inspect` answers for the ids it is given."""
        if args[0] == "ps":
            return "\n".join(held) + "\n"
        if args[0] == "inspect":
            return "".join(f"{held[arg]}\n" for arg in args if arg in held)
        return "12"

    env._engine_output = engine
    async with env._cpus_pinned(env._cpus_to_pin()):
        override = yaml.safe_load(env._resources_compose_path.read_text())
    env._cleanup_resources_compose_file()

    assert override["services"]["main"]["cpuset"] == "4-7"


@pytest.mark.parametrize("environment", ENVIRONMENTS)
async def test_two_starts_take_the_host_lock_in_turn_and_disjoint_cores(
    environment: type[docker_module.DockerEnvironment],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two GE starts on one host each pick cores and run `up` under the host lock, so
    the second picks once the first's main exists and their cores do not overlap."""
    lock_path = tmp_path / "cpuset.lock"
    monkeypatch.setattr(docker_module, "CPUSET_LOCK_PATH", lock_path)
    monkeypatch.setattr(docker_module.DockerEnvironment, "_cpuset_lock", asyncio.Lock())
    monkeypatch.delenv(CONTAINER_CPUS_ENV, raising=False)
    # A 12-CPU engine with one container already on cores 0-1.
    running = ["0-1"]
    events: list[tuple[str, str]] = []

    def host_lock_held() -> bool:
        """Whether another open file holds the host's cpuset flock right now."""
        with lock_path.open("a") as probe:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(probe, fcntl.LOCK_UN)
            return False

    def noted(session: str, step: str) -> None:
        """Log *step* for *session*, marked when the host lock is not held."""
        events.append((session, step if host_lock_held() else f"{step} unlocked"))

    async def start(session: str) -> None:
        """Start one environment on a faked engine, logging each pick and `up`."""
        config = {"docker_image": "ubuntu:24.04", "cpus": 4, "pin_cpus": True}
        env = _faked_environment(environment, tmp_path, session, config)

        async def pinned_cpusets() -> list[str]:
            """The engine's view: every container whose `up` has finished."""
            noted(session, "pick")
            return list(running)

        async def compose(command: list[str], *args: Any, **kwargs: Any) -> MagicMock:
            """Fake Compose: `up` notes whether the lock is held, then creates main."""
            if command[0] == "up":
                noted(session, "up")
                await asyncio.sleep(0)
                override = yaml.safe_load(env._resources_compose_path.read_text())
                running.append(override["services"]["main"]["cpuset"])
            return MagicMock()

        env._pinned_cpusets = pinned_cpusets
        env._run_docker_compose_command = compose
        await env.start(force_build=False)

    await asyncio.gather(start("a"), start("b"))

    first = events[0][0]
    second = "b" if first == "a" else "a"
    assert events == [(first, "pick"), (first, "up"), (second, "pick"), (second, "up")]
    assert running == ["0-1", "2-5", "6-9"]


@pytest.mark.parametrize("environment", ENVIRONMENTS)
async def test_a_task_that_leaves_pin_cpus_unset_starts_main_unpinned(
    environment: type[docker_module.DockerEnvironment],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With `pin_cpus` unset, main keeps its CPU quota with no `cpuset` and the start
    reads no other container's cores, so a task without the field runs as before."""
    monkeypatch.setattr(docker_module, "CPUSET_LOCK_PATH", tmp_path / "cpuset.lock")
    monkeypatch.delenv(CONTAINER_CPUS_ENV, raising=False)
    config = {"docker_image": "ubuntu:24.04", "cpus": 4}
    env = _faked_environment(environment, tmp_path, "unset", config)
    env._pinned_cpusets = AsyncMock(return_value=["0-1"])
    mains: list[dict[str, Any]] = []

    async def compose(command: list[str], *args: Any, **kwargs: Any) -> MagicMock:
        """Fake Compose: `up` records main's resources from the override it is given."""
        if command[0] == "up":
            override = yaml.safe_load(env._resources_compose_path.read_text())
            mains.append(override["services"]["main"])
        return MagicMock()

    env._run_docker_compose_command = compose
    await env.start(force_build=False)

    assert [(main.get("cpus"), "cpuset" in main) for main in mains] == [(4.0, False)]
    env._pinned_cpusets.assert_not_awaited()


@pytest.mark.parametrize("environment", ENVIRONMENTS)
async def test_pin_cpus_without_cpus_warns_and_starts_main_unpinned(
    environment: type[docker_module.DockerEnvironment],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`pin_cpus` on a task with no `cpus` logs a warning and starts main with no
    `cpuset`, reading no other container's cores."""
    monkeypatch.setattr(docker_module, "CPUSET_LOCK_PATH", tmp_path / "cpuset.lock")
    monkeypatch.delenv(CONTAINER_CPUS_ENV, raising=False)
    config = {"docker_image": "ubuntu:24.04", "pin_cpus": True}
    env = _faked_environment(environment, tmp_path, "no-cpus", config)
    env._pinned_cpusets = AsyncMock(return_value=["0-1"])
    env.logger = MagicMock()
    mains: list[dict[str, Any]] = []

    async def compose(command: list[str], *args: Any, **kwargs: Any) -> MagicMock:
        """Fake Compose: `up` records main's resources from the override it is given."""
        if command[0] == "up":
            override = yaml.safe_load(env._resources_compose_path.read_text())
            mains.append(override["services"]["main"])
        return MagicMock()

    env._run_docker_compose_command = compose
    await env.start(force_build=False)

    assert ["cpuset" in main for main in mains] == [False]
    env._pinned_cpusets.assert_not_awaited()
    warnings = [str(call.args[0]) for call in env.logger.warning.call_args_list]
    assert any("pin_cpus" in warning for warning in warnings)


@pytest.mark.parametrize("environment", ENVIRONMENTS)
@pytest.mark.parametrize(
    ("cpus", "platform", "error", "refusal", "ran"),
    [
        (2.5, "linux", ValueError, "whole number of CPUs", ["ps"]),
        (4, "win32", RuntimeError, "POSIX host", ["ps"]),
        (16, "linux", ValueError, "cannot pin 16 cores", ["down", "ps"]),
    ],
    ids=["fractional", "windows", "above-host"],
)
async def test_the_pin_refuses_cores_it_cannot_give_before_main_starts(
    environment: type[docker_module.DockerEnvironment],
    cpus: float,
    platform: str,
    error: type[Exception],
    refusal: str,
    ran: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fractional `cpus` or Windows host fails before Harbor's first Compose command,
    more cores than the 12-CPU host holds before `up`; `ps` is the start record's."""
    monkeypatch.setattr(docker_module, "CPUSET_LOCK_PATH", tmp_path / "cpuset.lock")
    monkeypatch.setattr(docker_module, "sys", SimpleNamespace(platform=platform))
    monkeypatch.delenv(CONTAINER_CPUS_ENV, raising=False)
    config = {"docker_image": "ubuntu:24.04", "cpus": cpus, "pin_cpus": True}
    env = _faked_environment(environment, tmp_path, "refused", config)
    env._pinned_cpusets = AsyncMock(return_value=["0-1"])
    env._run_docker_compose_command = AsyncMock(return_value=MagicMock())

    with pytest.raises(error, match=refusal):
        await env.start(force_build=False)

    commands = env._run_docker_compose_command.await_args_list
    assert [call.args[0][0] for call in commands] == ran
