"""Public CLI discovery and validation before durable run creation."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from ge_core.plugins.skill2env._upstream import cli


@pytest.mark.parametrize(
    "invalid",
    [
        ["--model", ""],
        ["--codex-version", ""],
        ["--generation-allowed-host", "http://example.com"],
    ],
)
def test_invalid_creator_options_leave_run_retryable(tmp_path, invalid):
    """Bad settings fail clearly before a selected run directory gains queued jobs."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "SKILL.md").write_text(
        "---\nname: csv\ndescription: CSV\n---\nProcess CSV."
    )
    run = tmp_path / "run"
    args = [
        "generate",
        "--input-root",
        str(source),
        "--out",
        str(tmp_path / "out"),
        "--run-dir",
        str(run),
        "--auth-json",
        str(tmp_path / "auth.json"),
        *invalid,
    ]
    with pytest.raises(SystemExit, match="invalid generation settings"):
        cli.main(args)
    assert not run.exists()


def test_public_module_cli_help():
    """Installed package imports expose the standalone CLI without private paths."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(cli.__file__).parents[4])
    result = subprocess.run(
        [sys.executable, "-m", "ge_core.plugins.skill2env", "--help"],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert "{generate,submit}" in result.stdout


@pytest.mark.parametrize(
    "module",
    ["ge_core.plugins.skill2env", "ge_core.plugins.skill2env._upstream"],
)
def test_local_generation_refused_before_docker_or_run_creation(tmp_path, module):
    """Both CLI entry points refuse shared-daemon builds before any side effects."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "SKILL.md").write_text(
        "---\nname: csv\ndescription: CSV\n---\nProcess CSV."
    )
    auth = tmp_path / "auth.json"
    auth.write_text("fake credential canary")
    docker_calls = tmp_path / "docker-calls"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(f"#!/bin/sh\necho called >> '{docker_calls}'\nexit 1\n")
    docker.chmod(0o700)
    run = tmp_path / "run"
    output = tmp_path / "out"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(cli.__file__).parents[4])
    env["PATH"] = str(bin_dir) + os.pathsep + env["PATH"]
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            module,
            "generate",
            "--input-root",
            str(source),
            "--out",
            str(output),
            "--run-dir",
            str(run),
            "--auth-json",
            str(auth),
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert result.returncode != 0
    assert "disposable VM" in result.stderr
    assert not docker_calls.exists()
    assert not run.exists()
    assert not output.exists()
    assert auth.read_text() == "fake credential canary"
