"""Each test suite imports only its own test modules, so it collects alone."""

from __future__ import annotations

import ast
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def _modules(suite: Path) -> set[str]:
    """The module names a suite's own folder offers its tests."""
    return {path.stem for path in suite.glob("**/*.py")}


def _imports(path: Path) -> set[str]:
    """Every top-level module a file imports, function-local imports included."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module.split(".")[0])
    return names


def test_each_suite_imports_only_its_own_test_modules() -> None:
    """No test imports a module that only another pytest testpath's folder holds."""
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())
    suites = [ROOT / p for p in config["tool"]["pytest"]["ini_options"]["testpaths"]]
    offered = {suite: _modules(suite) for suite in suites}
    strays = [
        f"{path.relative_to(ROOT)} imports {name}"
        for suite in suites
        for path in sorted(suite.glob("**/*.py"))
        for name in sorted(_imports(path))
        if name not in offered[suite]
        and any(name in mods for other, mods in offered.items() if other != suite)
    ]
    assert strays == []
