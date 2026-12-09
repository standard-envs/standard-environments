from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PACKAGE_ROOT = Path(__file__).parents[1]
TEST_ROOT = PACKAGE_ROOT / "tests"
PROBE_RELATIVE = Path("fixtures/direct_package_probe.py")
SUPPORT_FILES = (
    Path("direct_port_fakes.py"),
    Path("direct_source_fakes.py"),
    Path("fixtures/task_mcp_server.py"),
)
DIRECT_TESTS = (
    "test_apex_swe_port.py",
    "test_archipelago_loop_port.py",
    "test_archipelago_responses_port.py",
    "test_archipelago_singleshot_port.py",
    "test_archipelago_toolbelt_port.py",
    "test_archipelago_truncated_port.py",
    "test_atlas_agent_port.py",
    "test_atlas_lhaw_port.py",
    "test_direct_port_model.py",
    "test_enterprisebench_port.py",
    "test_enterpriseops_decomposer_port.py",
    "test_enterpriseops_planner_port.py",
    "test_enterpriseops_react_port.py",
    "test_harbor_task_tools.py",
)
# Review finding shown invalid: this row is the registry, not a copy of the skipif.
# Deriving it would mean parsing test source, and a missing row fails the smoke's
# no-skip check instead of passing without the binary.
#: Binaries a direct suite runs; the probe's PATH adds a link to each, nothing more.
#: None since 2026-12-09, when the one test that ran tmux became a mocked test.
PROBE_BINARIES: tuple[str, ...] = ()
LICENSE_FILES = (
    Path("LICENSE-MIT-APEX-SWE"),
    Path("LICENSE-MIT-ENTERPRISEBENCH"),
    Path("vendor/ARCHIPELAGO-LICENSE"),
    Path("vendor/ATLAS-LICENSE"),
    Path("vendor/ATLAS-LHAW-LICENSE"),
    Path("vendor/ENTERPRISEOPS-LICENSE"),
)


def _run(
    command: list[str], *, cwd: Path, timeout: int = 120
) -> subprocess.CompletedProcess[str]:
    env = {
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PATH": os.defpath,
    }
    return subprocess.run(
        command,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _assert_success(result: subprocess.CompletedProcess[str]) -> None:
    assert result.returncode == 0, (
        f"command exited {result.returncode}\nstdout:\n{result.stdout}\n"
        f"stderr:\n{result.stderr}"
    )


@pytest.fixture(scope="module")
def installed_wheel(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    owned_root = tmp_path_factory.mktemp("direct-package")
    wheel_dir = owned_root / "wheel"
    wheel_dir.mkdir()
    uv = shutil.which("uv")
    assert uv is not None

    build = _run(
        [
            uv,
            "build",
            "--wheel",
            "--out-dir",
            str(wheel_dir),
            str(PACKAGE_ROOT),
        ],
        cwd=owned_root,
    )
    _assert_success(build)
    wheels = tuple(wheel_dir.glob("ge_core-*.whl"))
    assert len(wheels) == 1
    wheel = wheels[0]

    installed = owned_root / "installed"
    install = _run(
        [
            uv,
            "pip",
            "install",
            "--no-deps",
            "--offline",
            "--target",
            str(installed),
            str(wheel),
        ],
        cwd=owned_root,
    )
    _assert_success(install)
    return installed, hashlib.sha256(wheel.read_bytes()).hexdigest()


@pytest.fixture()
def copied_test_root(tmp_path: Path) -> Path:
    copied = tmp_path / "tests"
    for relative in (*SUPPORT_FILES, *(Path(name) for name in DIRECT_TESTS)):
        destination = copied / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(TEST_ROOT / relative, destination)

    source_notices = PACKAGE_ROOT / "src/ge_core/benchmark_agents"
    for relative in LICENSE_FILES:
        destination = copied / "fixtures/package_sources" / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_notices / relative, destination)

    probe = copied / PROBE_RELATIVE
    probe.parent.mkdir(parents=True, exist_ok=True)
    if (TEST_ROOT / PROBE_RELATIVE).exists():
        shutil.copy2(TEST_ROOT / PROBE_RELATIVE, probe)
    return copied


def _probe_bin(directory: Path) -> Path:
    """A folder holding a link to each of `PROBE_BINARIES` found here, and nothing
    else, so the probe's PATH exposes no other host tool."""
    directory.mkdir()
    for name in PROBE_BINARIES:
        if (found := shutil.which(name)) is not None:
            (directory / name).symlink_to(found)
    return directory


def _probe_env(bin_dir: Path) -> dict[str, str]:
    """A minimal environment for the probe, its PATH the system default plus
    `bin_dir`."""
    return {
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "LITELLM_LOCAL_MODEL_COST_MAP": "true",
        "LITELLM_MODE": "PRODUCTION",
        "PATH": os.pathsep.join([os.defpath, str(bin_dir)]),
        "PYTEST_ADDOPTS": "",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    }


def _run_probe(
    installed: Path,
    copied_test_root: Path,
    run_directory: Path,
    *,
    timeout: int,
) -> subprocess.CompletedProcess[str]:
    run_directory.mkdir()
    return subprocess.run(
        [
            sys.executable,
            "-I",
            str(copied_test_root / PROBE_RELATIVE),
            str(installed),
            str(copied_test_root),
        ],
        cwd=run_directory,
        env=_probe_env(
            _probe_bin(run_directory.with_name(f"{run_directory.name}-bin"))
        ),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def test_installed_wheel_executes_all_direct_policy_suites(
    installed_wheel: tuple[Path, str], copied_test_root: Path, tmp_path: Path
) -> None:
    installed, wheel_digest = installed_wheel
    result = _run_probe(
        installed,
        copied_test_root,
        tmp_path / "outside-repository",
        timeout=180,
    )
    _assert_success(result)
    marker = next(
        line.removeprefix("DIRECT_PACKAGE_PROBE=")
        for line in result.stdout.splitlines()
        if line.startswith("DIRECT_PACKAGE_PROBE=")
    )
    evidence = json.loads(marker)
    assert evidence["collected"] > 0
    assert evidence["skipped"] == 0
    assert evidence["installed_root"] == str(installed.resolve())
    assert len(evidence["agent_module_origins"]) == 12
    assert len(wheel_digest) == 64
    print(f"DIRECT_PACKAGE_WHEEL_SHA256={wheel_digest}")
    print(f"DIRECT_PACKAGE_PROBE={json.dumps(evidence, sort_keys=True)}")


@pytest.mark.parametrize("installation_kind", ["absent", "editable-fallback"])
def test_probe_refuses_noninstalled_package_before_collection(
    installation_kind: str, copied_test_root: Path, tmp_path: Path
) -> None:
    installed = tmp_path / "not-installed"
    expected_error = "No module named 'ge_core'"
    if installation_kind == "editable-fallback":
        installed.mkdir()
        (installed / "ge_core").symlink_to(PACKAGE_ROOT / "src/ge_core")
        expected_error = "ge_core imported outside installed root"

    result = _run_probe(
        installed,
        copied_test_root,
        tmp_path / "outside-repository",
        timeout=30,
    )

    assert result.returncode != 0
    assert expected_error in result.stderr
    assert "test session starts" not in result.stdout
    assert "DIRECT_PACKAGE_PROBE=" not in result.stdout


def test_probe_path_exposes_only_the_declared_binaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past the system default, the probe's PATH holds exactly `PROBE_BINARIES`,
    whatever else the caller's PATH carries."""
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in (*PROBE_BINARIES, "git", "curl", "docker"):
        (tools / name).write_text("#!/bin/sh\nexit 0\n")
        (tools / name).chmod(0o755)
    monkeypatch.setenv("PATH", str(tools))
    seen: dict[str, str] = {}

    def record(
        command: list[str], *, env: dict[str, str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        """Keep the probe's environment instead of running it."""
        seen.update(env)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(subprocess, "run", record)
    _run_probe(tmp_path / "installed", tmp_path / "tests", tmp_path / "run", timeout=1)

    default = set(os.defpath.split(os.pathsep))
    extra = [entry for entry in seen["PATH"].split(os.pathsep) if entry not in default]
    exposed = {name for folder in extra for name in os.listdir(folder)}
    assert exposed == set(PROBE_BINARIES)
