"""Pytest does not turn an empty target selection into a full run."""

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from ge_core import pytest_target_guard

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    "config_path",
    [
        "pyproject.toml",
        "packages/ge-core/pyproject.toml",
        "packages/ge-criteria/pyproject.toml",
        "packages/ge-okf/pyproject.toml",
    ],
)
def test_pytest_with_no_target_does_not_collect_the_default_directory(
    tmp_path: Path, config_path: str
) -> None:
    """An empty shell expansion must not execute tests in the current directory."""
    (tmp_path / "test_sentinel.py").write_text("def test_sentinel(): pass\n")
    env = os.environ | {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_ADDOPTS": ""}
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            str(ROOT / config_path),
            "--noconftest",
            "-q",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 5, result.stdout + result.stderr
    assert "no test files" in result.stdout + result.stderr
    assert "1 passed" not in result.stdout


def test_guard_exits_for_an_empty_parsed_target_list(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An empty parsed list cannot use configured defaults or the current directory."""
    config = SimpleNamespace(
        known_args_namespace=SimpleNamespace(file_or_dir=[], help=False, version=0)
    )
    with pytest.raises(SystemExit) as result:
        pytest_target_guard.pytest_load_initial_conftests(config)
    assert result.value.code == 5
    assert "no test files" in capsys.readouterr().err


def test_guard_accepts_an_explicit_target_source() -> None:
    """An explicit file, node, or directory remains a valid pytest target."""
    config = SimpleNamespace(
        known_args_namespace=SimpleNamespace(file_or_dir=["."], help=False, version=0)
    )
    assert pytest_target_guard.pytest_load_initial_conftests(config) is None


def test_empty_target_stops_before_initial_conftest_import(tmp_path: Path) -> None:
    """A broken conftest cannot prevent the empty-target result."""
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\naddopts = -p ge_core.pytest_target_guard\n"
    )
    (tmp_path / "conftest.py").write_text('raise RuntimeError("unexpected import")\n')
    env = os.environ | {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_ADDOPTS": ""}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 5, result.stdout + result.stderr
    assert "no test files" in result.stdout + result.stderr
    assert "unexpected import" not in result.stderr


@pytest.mark.parametrize(
    "target", ["test_sentinel.py", "test_sentinel.py::test_sentinel", ".", "tests"]
)
def test_pytest_runs_an_explicit_target(tmp_path: Path, target: str) -> None:
    """Files, the current directory, and another directory retain their behavior."""
    (tmp_path / "tests").mkdir()
    location = tmp_path / "tests" if target == "tests" else tmp_path
    (location / "test_sentinel.py").write_text("def test_sentinel(): pass\n")
    env = os.environ | {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_ADDOPTS": ""}
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            str(ROOT / "pyproject.toml"),
            "--noconftest",
            "-q",
            target,
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout
