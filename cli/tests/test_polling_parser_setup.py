"""The polling parser is installed once before the gate's lanes, never by a lane."""

from __future__ import annotations

import ast
import json
import shutil
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import parser_install
import pytest
from parser_install import ensure_parser_installed

from scripts import run_touched_tests as gate
from scripts.polling_guard import javascript

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "scripts/polling_guard/parser"
NODE_VERSION = (ROOT / ".nvmrc").read_text().strip()
PROBE = json.dumps(
    {
        "version": 1,
        "nodeVersion": NODE_VERSION,
        "configNames": [],
        "documents": [{"path": "a.ts", "source": "run();", "mode": "ts"}],
    }
).encode()
SETUP = "scripts/polling_guard/parser/setup.sh"
READER = "cli/tests/test_reads_parser.py"
OTHER = "cli/tests/test_other.py"


def _tracked_tree(root: Path) -> None:
    """A git tree whose one test reaches the parser module through another module."""
    files = {
        "scripts/__init__.py": "",
        "scripts/polling_guard/__init__.py": "",
        "scripts/polling_guard/javascript.py": "def analyze_batch(): ...\n",
        "scripts/polling_guard/config.py": (
            "from scripts.polling_guard.javascript import analyze_batch\n"
        ),
        SETUP: "#!/bin/sh\n",
        READER: "from scripts.polling_guard import config\n\n\ndef test_it(): ...\n",
        OTHER: "def test_it(): ...\n",
    }
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)


@pytest.mark.parametrize(
    ("paths", "roots", "installs"),
    [
        ([READER], [], 1),
        ([OTHER], ["cli/tests"], 1),
        ([OTHER], [], 0),
    ],
)
def test_gate_installs_the_parser_once_before_the_lanes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    paths: list[str],
    roots: list[str],
    installs: int,
) -> None:
    """A selected file that reaches the parser makes one install, ahead of the lanes."""
    monkeypatch.chdir(tmp_path)
    _tracked_tree(tmp_path)
    commands: list[list[str]] = []
    monkeypatch.setattr(gate, "run", commands.append)
    gate.execute(paths, python_roots=roots, lint_python=False)
    setups = [i for i, command in enumerate(commands) if SETUP in command]
    lanes = [i for i, command in enumerate(commands) if "gate" in command]
    assert len(setups) == installs
    assert len(lanes) == 1
    assert all(index < lanes[0] for index in setups)


def _package_copy(tmp_path: Path) -> Path:
    """The real parser package without its node_modules, beside the pinned Node file."""
    package = tmp_path / "tree/scripts/polling_guard/parser"
    shutil.copytree(PACKAGE, package, ignore=shutil.ignore_patterns("node_modules"))
    shutil.copy(ROOT / ".nvmrc", tmp_path / "tree/.nvmrc")
    return package


def _declared(package: Path) -> list[str]:
    """The dependencies the package declares, which the worker imports."""
    return list(json.loads((package / "package.json").read_text())["dependencies"])


def _install_dependencies(package: Path, names: list[str]) -> None:
    """Leave *names* in node_modules the way an install does."""
    for name in names:
        (package / "node_modules" / name).mkdir(parents=True)
        (package / "node_modules" / name / "package.json").write_text("{}")


def test_an_installed_package_starts_no_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With every declared dependency present, no install is started."""
    package = _package_copy(tmp_path)
    _install_dependencies(package, _declared(package))

    def refuse(*args: object, **kwargs: object) -> None:
        """Fail if anything starts a process."""
        raise AssertionError("an installed package was installed again")

    monkeypatch.setattr(parser_install.subprocess, "run", refuse)
    assert ensure_parser_installed(package) is False


def test_one_missing_dependency_starts_one_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A half-built package is set up again, by its own setup script."""
    package = _package_copy(tmp_path)
    _install_dependencies(package, _declared(package)[:-1])
    started: list[list[str]] = []
    monkeypatch.setattr(
        parser_install.subprocess, "run", lambda command, **_: started.append(command)
    )
    assert ensure_parser_installed(package) is True
    assert started == [["sh", str(package / "setup.sh")]]


def test_two_starters_on_a_bare_tree_install_once_and_neither_reads_half_a_package(
    tmp_path: Path,
) -> None:
    """The second starter waits for the first install, then parses a whole package."""
    package = _package_copy(tmp_path)
    node = javascript._pinned_node(NODE_VERSION)
    if node is None:
        pytest.skip(f"Node {NODE_VERSION} is not installed")
    barrier = threading.Barrier(2)

    def start() -> tuple[bool, int]:
        """What one pytest process does: provision, then parse."""
        barrier.wait()
        installed = ensure_parser_installed(package)
        parsed = subprocess.run(
            [node, str(package / "src/worker.mjs")], input=PROBE, capture_output=True
        )
        return installed, parsed.returncode

    with ThreadPoolExecutor(2) as pool:
        starters = [pool.submit(start), pool.submit(start)]
        results = [starter.result() for starter in starters]
    assert sorted(installed for installed, _ in results) == [False, True]
    assert [code for _, code in results] == [0, 0]


def test_every_test_that_reads_the_parser_uses_the_one_shared_fixture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gate's own reader list, so a new reader gets the fixture or fails here."""
    monkeypatch.chdir(ROOT)
    readers = gate.import_readers(gate.PARSER_MODULE)
    assert readers
    for path in readers:
        imported = {
            alias.name
            for node in ast.walk(ast.parse((ROOT / path).read_text()))
            if isinstance(node, ast.ImportFrom) and node.module == "parser_install"
            for alias in node.names
        }
        assert "parser_setup" in imported, f"{path} does not use the shared fixture"
    for path in (ROOT / "cli/tests").glob("*.py"):
        defined = {
            node.name
            for node in ast.walk(ast.parse(path.read_text()))
            if isinstance(node, ast.FunctionDef)
        }
        if path.name != "parser_install.py":
            assert "parser_setup" not in defined, f"{path.name} installs on its own"
