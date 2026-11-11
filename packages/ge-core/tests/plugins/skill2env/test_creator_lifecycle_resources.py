"""Creator cleanup and Docker resource bounds survive failure and caller overrides."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from ge_core.plugins.skill2env._upstream import generator
from ge_core.plugins.skill2env._upstream.task_config import (
    ENVIRONMENT_CPUS,
    ENVIRONMENT_MEMORY_MB,
)


def _runner(tmp_path: Path, **kwargs):
    """Create a native-login runner without invoking Docker."""
    auth = tmp_path / "auth.json"
    auth.write_text("{}")
    return generator.ContainerizedCodexRunner(auth_json=auth, **kwargs)


def test_network_cleanup_failure_still_removes_private_home_and_can_retry(tmp_path):
    """Network teardown failures cannot retain private state or lose retry ownership."""
    runner = _runner(tmp_path)
    home = runner._ensure_shared_codex_home()
    (home / "session.json").write_text("private prompts")
    attempts = []

    async def close(command):
        """Fail the first teardown, then permit a second cleanup attempt."""
        attempts.append(command)
        if len(attempts) == 1:
            raise RuntimeError("owned network teardown failed")

    network = SimpleNamespace(close=close)
    runner._creator_network = network
    with pytest.raises(RuntimeError, match="owned network teardown failed"):
        runner.close()
    assert not home.exists()
    assert runner._shared_codex_home is None
    assert runner._creator_network is network
    runner.close()
    assert len(attempts) == 2
    assert runner._creator_network is None


def test_private_home_cleanup_failure_is_visible_and_retryable(tmp_path, monkeypatch):
    """Private cleanup errors remain visible and retain the directory for retry."""
    runner = _runner(tmp_path)
    home = runner._ensure_shared_codex_home()
    remove = generator.shutil.rmtree

    def refuse(path):
        """Model a temporary permission failure when deleting private state."""
        raise PermissionError("private home removal failed")

    monkeypatch.setattr(generator.shutil, "rmtree", refuse)
    with pytest.raises(PermissionError, match="private home removal failed"):
        runner.close()
    assert runner._shared_codex_home == home and home.is_dir()
    monkeypatch.setattr(generator.shutil, "rmtree", remove)
    runner.close()
    assert not home.exists()


@pytest.mark.parametrize(
    "container_args, expected",
    [
        ((), (str(ENVIRONMENT_CPUS), f"{ENVIRONMENT_MEMORY_MB}m", "256")),
        (
            ("--cpus", "1", "--memory", "2048m", "--pids-limit", "128"),
            ("1", "2048m", "128"),
        ),
        (("--cpus=1", "--memory=2048m", "--pids-limit=128"), ("1", "2048m", "128")),
        (("--memory", "8192m"), (str(ENVIRONMENT_CPUS), "8192m", "256")),
    ],
)
@pytest.mark.parametrize("network_equals", [False, True])
def test_actual_creator_command_bounds_resources_and_preserves_network(
    tmp_path, monkeypatch, container_args, expected, network_equals
):
    """Docker fills missing resource limits and preserves trusted caller arguments."""
    network = (
        ("--network=container:trusted",)
        if network_equals
        else ("--network", "container:trusted")
    )
    runner = _runner(
        tmp_path, container_args=(*container_args, *network, "--label", "job=retained")
    )
    command = []

    def capture(argv, **kwargs):
        """Capture Docker's actual argv before an execution process can start."""
        command.extend(argv)
        raise OSError("captured Docker command")

    monkeypatch.setattr(generator.subprocess, "Popen", capture)
    try:
        with pytest.raises(generator.GeneratorError, match="captured Docker command"):
            runner._execute_codex(
                workspace=tmp_path,
                prompt="test",
                transcript_path=tmp_path / "transcript.log",
                output_path=tmp_path / "output.json",
                timeout=1,
                state_dir=tmp_path,
                variant_index=0,
            )
        assert command[:2] == ["docker", "run"]
        for flag, value in zip(
            ("--cpus", "--memory", "--pids-limit"), expected, strict=True
        ):
            matches = [
                argument.removeprefix(flag + "=")
                if argument.startswith(flag + "=")
                else command[index + 1]
                for index, argument in enumerate(command)
                if argument == flag or argument.startswith(flag + "=")
            ]
            assert matches == [value]
        assert all(argument in command for argument in network)
        assert command[command.index("--label") + 1] == "job=retained"
        assert "no-new-privileges" in command
        assert command[command.index("--cap-drop") + 1] == "ALL"
    finally:
        runner.close()


JVM = "-Dhttps.proxyHost=172.18.0.2 -Dhttps.proxyPort=3128"


def test_standalone_owned_network_keeps_resource_bounds(tmp_path, monkeypatch):
    """Standalone creator runs receive all resource bounds alongside owned egress."""
    runner = _runner(tmp_path)
    runner._creator_network = SimpleNamespace(
        owner="owned-creator",
        proxy_environment=lambda: {},
        container_environment=lambda: {"JAVA_TOOL_OPTIONS": JVM},
    )
    command = []

    def capture(argv, **kwargs):
        """Capture standalone Docker arguments without starting the container."""
        command.extend(argv)
        raise OSError("captured Docker command")

    monkeypatch.setattr(generator.subprocess, "Popen", capture)
    try:
        with pytest.raises(generator.GeneratorError, match="captured Docker command"):
            runner._execute_codex(
                workspace=tmp_path,
                prompt="test",
                transcript_path=tmp_path / "transcript.log",
                output_path=tmp_path / "output.json",
                timeout=1,
                state_dir=tmp_path,
                variant_index=0,
            )
        assert command[command.index("--network") + 1] == "container:owned-creator"
        assert command[command.index("--cpus") + 1] == str(ENVIRONMENT_CPUS)
        assert command[command.index("--memory") + 1] == f"{ENVIRONMENT_MEMORY_MB}m"
        assert command[command.index("--pids-limit") + 1] == "256"
        # Maven or Gradle in the creator reach the proxy the same way builds do
        assert f"JAVA_TOOL_OPTIONS={JVM}" in command
    finally:
        runner._creator_network = None
        runner.close()
