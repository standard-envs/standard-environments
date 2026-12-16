"""Check the CLI release workflow's publishing configuration."""

import os
import shlex
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/pypi-publish.yml"


def _workflow() -> dict:
    """Read Actions configuration using its literal keys and values."""
    return yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)


def test_release_and_manual_runs_have_separate_queues() -> None:
    """A tag push queues behind releases for its ref, separately from builds."""
    concurrency = _workflow()["concurrency"]
    assert (
        concurrency["group"]
        == "pypi-publish-${{ github.event_name }}-${{ github.ref }}"
    )
    assert concurrency["cancel-in-progress"] == "false"


def test_cli_release_build_uses_no_shared_uv_cache() -> None:
    """The build runner's default cache setting cannot affect releases."""
    steps = _workflow()["jobs"]["build"]["steps"]
    setup_uv = next(
        step for step in steps if step.get("uses", "").startswith("astral-sh/setup-uv@")
    )
    assert setup_uv["with"]["enable-cache"] == "false"


def test_both_cli_builds_require_hashes_for_the_shared_backend_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both build commands receive the shared constraints and hash mode."""
    uv = tmp_path / "uv"
    uv.write_text('#!/bin/sh\nprintf "%s\\n" "$*"\n')
    uv.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    steps = _workflow()["jobs"]["build"]["steps"]
    build = next(
        step["run"] for step in steps if step.get("name") == "Build both distributions"
    )
    output = subprocess.check_output(["bash", "-e", "-c", build], text=True)
    commands = [shlex.split(line) for line in output.splitlines()]
    for package, command in zip(
        ("standardenvs-core", "standardenvs"), commands, strict=True
    ):
        assert command[command.index("--package") + 1] == package
        assert command[command.index("--out-dir") + 1] == f"dist/{package}"
        assert "--require-build-hashes" in command
        constraint = command[command.index("--build-constraints") + 1]
        assert constraint == "images/batch-runner/build-backends/hatchling.txt"


@pytest.mark.parametrize(
    ("name", "needs", "environment", "package"),
    [
        ("publish-testpypi-core", "build", "testpypi", "standardenvs-core"),
        ("publish-testpypi", "publish-testpypi-core", "testpypi-cli", "standardenvs"),
        ("publish-pypi-core", "publish-testpypi", "pypi", "standardenvs-core"),
        ("publish-pypi", "publish-pypi-core", "pypi-cli", "standardenvs"),
    ],
)
def test_each_package_has_its_own_trusted_publisher(
    name: str, needs: str, environment: str, package: str
) -> None:
    """Both indexes publish core before the CLI and use distinct publishers."""
    job = _workflow()["jobs"][name]
    assert job["needs"] == needs
    assert "github.event_name == 'push'" in job["if"]
    assert "always()" not in job["if"]
    assert job["environment"] == environment
    assert job["env"]["PACKAGE"] == package
    download, publish = job["steps"]
    assert download["with"] == {"name": "cli-distributions", "path": "dist/"}
    assert publish["uses"].startswith("pypa/gh-action-pypi-publish@")
    assert publish["with"]["packages-dir"] == "dist/${{ env.PACKAGE }}/"
    if environment.startswith("testpypi"):
        assert publish["with"]["repository-url"] == "https://test.pypi.org/legacy/"
    else:
        assert "repository-url" not in publish["with"]
