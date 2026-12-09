from __future__ import annotations

import ast
import os
import runpy
import shutil
import subprocess
import sys
import tomllib
import types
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


def test_direct_suites_package_configuration_and_sources() -> None:
    """The package configuration selects the agents, support and notices."""
    config = tomllib.loads((PACKAGE_ROOT / "pyproject.toml").read_text())
    build = config["tool"]["hatch"]["build"]
    assert build["targets"]["wheel"]["packages"] == ["src/ge_core"]
    assert build["hooks"]["custom"]["path"] == "hatch_build.py"
    probe = ast.parse((TEST_ROOT / PROBE_RELATIVE).read_text())
    assignments = {
        node.targets[0].id: ast.literal_eval(node.value)
        for node in probe.body
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id in {"AGENT_MODULES", "DIRECT_TESTS"}
    }
    agents = assignments["AGENT_MODULES"]
    assert assignments["DIRECT_TESTS"] == DIRECT_TESTS
    assert len(agents) == 12
    agent_root = PACKAGE_ROOT / "src/ge_core/benchmark_agents"
    assert (agent_root / "mcp_stdio.py").is_file()
    assert all((agent_root / f"{name}.py").is_file() for name in agents)
    assert all((agent_root / name).is_file() for name in LICENSE_FILES)
    assert all((TEST_ROOT / name).is_file() for name in (*DIRECT_TESTS, *SUPPORT_FILES))


@pytest.mark.parametrize("target", ["wheel", "sdist"])
@pytest.mark.parametrize("canonical_exists", [False, True])
def test_build_hook_selects_the_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str, canonical_exists: bool
) -> None:
    """The hook includes the canonical catalog or the packaged fallback."""
    interface = types.ModuleType("hatchling.builders.hooks.plugin.interface")
    interface.BuildHookInterface = object
    monkeypatch.setitem(sys.modules, interface.__name__, interface)
    hook = runpy.run_path(str(PACKAGE_ROOT / "hatch_build.py"))["CustomBuildHook"]
    root = tmp_path / "repo/packages/ge-core"
    fallback = root / "src/ge_core/data/agent_catalog.json"
    fallback.parent.mkdir(parents=True)
    fallback.write_text("fallback")
    canonical = tmp_path / "repo/okf/agents/catalog.json"
    if canonical_exists:
        canonical.parent.mkdir(parents=True)
        canonical.write_text("canonical")
    build_data = {"force_include": {}}
    hook.initialize(
        types.SimpleNamespace(root=str(root), target_name=target), "1", build_data
    )
    source = canonical if canonical_exists else fallback
    destination = (
        "src/" if target == "sdist" else ""
    ) + "ge_core/data/agent_catalog.json"
    assert build_data == {"force_include": {str(source): destination}}


@pytest.fixture()
def probe_functions(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Load the probe while restoring its environment after the test."""
    for name in (
        "LITELLM_MODE",
        "LITELLM_LOCAL_MODEL_COST_MAP",
        "PYTEST_ADDOPTS",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
    ):
        monkeypatch.setenv(name, "original")
    return runpy.run_path(str(TEST_ROOT / PROBE_RELATIVE))


def test_probe_checks_installed_module_origins(
    probe_functions: dict, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A source-tree import fails even when another module is installed."""
    check = probe_functions["_assert_package_origins"]
    installed = tmp_path / "installed"
    modules = {
        "ge_core": types.SimpleNamespace(
            __file__=str(installed / "ge_core/__init__.py")
        ),
        "ge_core.agent": types.SimpleNamespace(
            __file__=str(installed / "ge_core/agent.py")
        ),
    }
    monkeypatch.setitem(
        check.__globals__, "sys", types.SimpleNamespace(modules=modules)
    )
    assert check(installed) == {
        "ge_core": str(installed / "ge_core/__init__.py"),
        "ge_core.agent": str(installed / "ge_core/agent.py"),
    }
    modules["ge_core.agent"].__file__ = str(tmp_path / "checkout/ge_core/agent.py")
    with pytest.raises(AssertionError, match="imported outside installed root"):
        check(installed)


def test_probe_counts_collection_and_skips(probe_functions: dict) -> None:
    """The probe counts collected cases and distinct skipped node IDs."""
    counts = probe_functions["Counts"]()
    counts.pytest_collection_finish(types.SimpleNamespace(items=[1, 2, 3]))
    counts.pytest_runtest_logreport(types.SimpleNamespace(skipped=True, nodeid="a"))
    counts.pytest_runtest_logreport(types.SimpleNamespace(skipped=True, nodeid="a"))
    counts.pytest_runtest_logreport(types.SimpleNamespace(skipped=False, nodeid="b"))
    assert counts.collected == 3
    assert counts.skipped == {"a"}


def test_probe_compares_installed_license_content(
    probe_functions: dict, tmp_path: Path
) -> None:
    """A missing or changed notice cannot pass the probe's license check."""
    installed = tmp_path / "installed"
    test_root = tmp_path / "tests"
    for name in LICENSE_FILES:
        for path in (
            installed / "ge_core/benchmark_agents" / name,
            test_root / "fixtures/package_sources" / name,
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"notice")
    check = probe_functions["_assert_licenses"]
    check(installed, test_root)
    (installed / "ge_core/benchmark_agents" / LICENSE_FILES[0]).write_bytes(b"wrong")
    with pytest.raises(AssertionError):
        check(installed, test_root)


def test_probe_rejects_source_runtime_imports(probe_functions: dict) -> None:
    """Source-only runtimes cannot be imported during the probe."""
    finder = probe_functions["RefuseSourceRuntime"]()
    with pytest.raises(ModuleNotFoundError, match="source runtime import refused"):
        finder.find_spec("langgraph.runtime")
    assert finder.find_spec("ge_core.benchmark_agents") is None


def test_probe_refuses_network_but_keeps_unix_sockets(
    probe_functions: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The probe blocks DNS and internet sockets while allowing Unix sockets."""

    class Socket:
        """Socket stand-in that records connections the guard permits."""

        def __init__(self, family: int) -> None:
            """Create a socket in the requested family."""
            self.family = family
            self.connected = None

        def connect(self, address: object) -> None:
            """Record the address."""
            self.connected = address

        def connect_ex(self, address: object) -> int:
            """Record the address and return success."""
            self.connected = address
            return 0

    install = probe_functions["_install_network_guard"]
    socket_api = types.SimpleNamespace(socket=Socket, AF_INET=2, AF_INET6=10)
    monkeypatch.setitem(install.__globals__, "socket", socket_api)
    attempts = install()
    with pytest.raises(AssertionError, match="DNS lookup refused"):
        socket_api.getaddrinfo("example.test", 443)
    with pytest.raises(AssertionError, match="internet connection refused"):
        Socket(2).connect(("127.0.0.1", 443))
    with pytest.raises(AssertionError, match="internet connection refused"):
        Socket(10).connect_ex(("::1", 443))
    unix = Socket(1)
    assert unix.connect_ex("/socket") == 0
    assert unix.connected == "/socket"
    assert attempts == ["dns", "connect:('127.0.0.1', 443)", "connect_ex:('::1', 443)"]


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
