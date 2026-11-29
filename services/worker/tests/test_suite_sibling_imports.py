"""Each test suite imports only its own test modules, so it collects alone."""

from __future__ import annotations

import ast
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def _modules(suite: Path) -> set[str]:
    """The module names a suite's own folder offers its tests."""
    return {path.stem for path in suite.glob("**/*.py")}


# Review finding (P2) invalid: a dotted import such as `services.api.tests.x`
# resolves from the repository root whichever suite is collected, so it cannot
# break a suite collected alone; test_display_preparation_lifecycle.py imports one
# and collects alone (73 tests). Only a bare name depends on the importer's folder.
def _imports(path: Path) -> set[str]:
    """Every top-level module a file imports, function-local imports included."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module.split(".")[0])
    return names


def _strays(root: Path, suites: list[Path]) -> list[str]:
    """Bare imports of a module that only another suite's folder holds."""
    offered = {suite: _modules(suite) for suite in suites}
    return [
        f"{path.relative_to(root)} imports {name}"
        for suite in suites
        for path in sorted(suite.glob("**/*.py"))
        for name in sorted(_imports(path))
        if name not in offered[suite]
        and any(name in mods for other, mods in offered.items() if other != suite)
    ]


def test_each_suite_imports_only_its_own_test_modules() -> None:
    """No test imports a module that only another pytest testpath's folder holds."""
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())
    paths = config["tool"]["pytest"]["ini_options"]["testpaths"]
    assert _strays(ROOT, [ROOT / p for p in paths]) == []


def test_a_bare_import_of_another_suite_is_a_stray(tmp_path: Path) -> None:
    """Top-level and function-local bare imports of another suite's module are
    caught; an own-suite import and a root-qualified path are not."""
    api, worker = tmp_path / "svc/api/tests", tmp_path / "svc/worker/tests"
    api.mkdir(parents=True)
    worker.mkdir(parents=True)
    (api / "test_helper.py").write_text("X = 1\n")
    (worker / "test_own.py").write_text("Y = 2\n")
    (worker / "test_a.py").write_text("from test_helper import X\n")
    (worker / "test_b.py").write_text("def f():\n    import test_helper\n")
    (worker / "test_c.py").write_text("from test_own import Y\n")
    (worker / "test_d.py").write_text("from svc.api.tests.test_helper import X\n")

    assert _strays(tmp_path, [api, worker]) == [
        "svc/worker/tests/test_a.py imports test_helper",
        "svc/worker/tests/test_b.py imports test_helper",
    ]
