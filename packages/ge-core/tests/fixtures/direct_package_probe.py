from __future__ import annotations

import os

os.environ["LITELLM_MODE"] = "PRODUCTION"
os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "true"
os.environ["PYTEST_ADDOPTS"] = ""
os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"

import importlib.abc
import json
import socket
import sys
from pathlib import Path
from typing import Any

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
AGENT_MODULES = (
    "apex_swe",
    "archipelago_loop",
    "archipelago_responses",
    "archipelago_singleshot",
    "archipelago_toolbelt",
    "archipelago_truncated",
    "atlas_agent",
    "atlas_lhaw",
    "enterprisebench",
    "enterpriseops_decomposer",
    "enterpriseops_planner",
    "enterpriseops_react",
)
LICENSE_FILES = (
    Path("LICENSE-MIT-APEX-SWE"),
    Path("LICENSE-MIT-ENTERPRISEBENCH"),
    Path("vendor/ARCHIPELAGO-LICENSE"),
    Path("vendor/ATLAS-LICENSE"),
    Path("vendor/ATLAS-LHAW-LICENSE"),
    Path("vendor/ENTERPRISEOPS-LICENSE"),
)
FORBIDDEN_TOP_LEVEL = frozenset(
    {
        "agent_harness",
        "archipelago",
        "integration",
        "langchain",
        "langgraph",
        "openhands",
        "runner",
    }
)


class RefuseSourceRuntime(importlib.abc.MetaPathFinder):
    def find_spec(
        self,
        fullname: str,
        path: object = None,
        target: object = None,
    ) -> None:
        del path, target
        if fullname.partition(".")[0] in FORBIDDEN_TOP_LEVEL:
            raise ModuleNotFoundError(f"source runtime import refused: {fullname}")
        return None


class Counts:
    def __init__(self) -> None:
        self.collected = 0
        self.skipped: set[str] = set()

    def pytest_collection_finish(self, session: Any) -> None:
        self.collected = len(session.items)

    def pytest_runtest_logreport(self, report: Any) -> None:
        if report.skipped:
            self.skipped.add(report.nodeid)


def _assert_forbidden_unloaded() -> None:
    loaded = sorted(FORBIDDEN_TOP_LEVEL.intersection(sys.modules))
    assert not loaded, f"source runtime modules loaded: {loaded}"


def _remove_checkout_paths(installed: Path) -> None:
    allowed_roots = (Path(sys.base_prefix).resolve(), Path(sys.prefix).resolve())
    kept = []
    for entry in sys.path:
        if not entry:
            continue
        resolved = Path(entry).resolve()
        if resolved == installed or any(
            resolved.is_relative_to(root) for root in allowed_roots
        ):
            kept.append(entry)
    sys.path[:] = kept
    assert all(not entry.endswith(".whl") for entry in sys.path)


def _install_network_guard() -> list[str]:
    attempts: list[str] = []
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def refuse_dns(*args: object, **kwargs: object) -> None:
        del args, kwargs
        attempts.append("dns")
        raise AssertionError("DNS lookup refused by installed-package probe")

    def refuse_connect(sock: socket.socket, address: Any) -> None:
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            attempts.append(f"connect:{address!r}")
            raise AssertionError(
                "internet connection refused by installed-package probe"
            )
        original_connect(sock, address)

    def refuse_connect_ex(sock: socket.socket, address: Any) -> int:
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            attempts.append(f"connect_ex:{address!r}")
            raise AssertionError(
                "internet connection refused by installed-package probe"
            )
        return original_connect_ex(sock, address)

    socket.getaddrinfo = refuse_dns  # type: ignore[assignment]
    socket.gethostbyaddr = refuse_dns  # type: ignore[assignment]
    socket.gethostbyname = refuse_dns  # type: ignore[assignment]
    socket.gethostbyname_ex = refuse_dns  # type: ignore[assignment]
    socket.getnameinfo = refuse_dns  # type: ignore[assignment]
    socket.socket.connect = refuse_connect  # type: ignore[assignment]
    socket.socket.connect_ex = refuse_connect_ex  # type: ignore[assignment]
    return attempts


def _assert_package_origins(installed: Path) -> dict[str, str]:
    origins: dict[str, str] = {}
    for name, module in tuple(sys.modules.items()):
        if name != "ge_core" and not name.startswith("ge_core."):
            continue
        origin = getattr(module, "__file__", None)
        if origin is None:
            continue
        resolved = Path(origin).resolve()
        assert resolved.is_relative_to(installed), (
            f"{name} imported outside installed root: {resolved}"
        )
        origins[name] = str(resolved)
    return origins


def _assert_licenses(installed: Path, test_root: Path) -> None:
    installed_notices = installed / "ge_core/benchmark_agents"
    source_notices = test_root / "fixtures/package_sources"
    for relative in LICENSE_FILES:
        assert (installed_notices / relative).read_bytes() == (
            source_notices / relative
        ).read_bytes()


def main() -> int:
    assert len(sys.argv) == 3, "expected installed-root and copied-test-root"
    installed = Path(sys.argv[1]).resolve()
    test_root = Path(sys.argv[2]).resolve()
    _remove_checkout_paths(installed)
    sys.path.insert(0, str(installed))

    import ge_core

    if ge_core.__file__ is None:
        raise ModuleNotFoundError("No module named 'ge_core'")
    ge_core_origin = Path(ge_core.__file__).resolve()
    assert ge_core_origin.is_relative_to(installed), (
        f"ge_core imported outside installed root: {ge_core_origin}"
    )
    _assert_forbidden_unloaded()
    sys.meta_path.insert(0, RefuseSourceRuntime())
    sys.path.insert(1, str(test_root))

    agent_root = installed / "ge_core/benchmark_agents"
    assert (agent_root / "mcp_stdio.py").is_file()
    _assert_licenses(installed, test_root)
    network_attempts = _install_network_guard()

    pytest_ini = test_root / "pytest.ini"
    pytest_ini.write_text("[pytest]\nasyncio_mode = auto\n", encoding="utf-8")
    import pytest

    counts = Counts()
    status = pytest.main(
        [
            "-c",
            str(pytest_ini),
            "-p",
            "pytest_asyncio.plugin",
            "--asyncio-mode=auto",
            *(str(test_root / name) for name in DIRECT_TESTS),
        ],
        plugins=[counts],
    )

    _assert_forbidden_unloaded()
    assert not network_attempts, f"network attempts were made: {network_attempts}"
    origins = _assert_package_origins(installed)
    agent_origins = {
        name: origins[f"ge_core.benchmark_agents.{name}"] for name in AGENT_MODULES
    }
    assert counts.collected > 0
    evidence = {
        "agent_module_origins": agent_origins,
        "collected": counts.collected,
        "installed_root": str(installed),
        "network_attempts": len(network_attempts),
        "skipped": len(counts.skipped),
    }
    print(f"DIRECT_PACKAGE_PROBE={json.dumps(evidence, sort_keys=True)}")
    return int(status)


if __name__ == "__main__":
    raise SystemExit(main())
