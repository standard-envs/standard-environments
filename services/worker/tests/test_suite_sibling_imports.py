"""Each service suite imports only its own test modules, so it collects alone."""

from __future__ import annotations

import re
from pathlib import Path

SERVICES = Path(__file__).resolve().parents[2]
SIBLING_IMPORT = re.compile(r"^from (test_\w+) import", re.MULTILINE)


def test_each_suite_imports_only_its_own_test_modules() -> None:
    """A `from test_x import` in api or worker tests names a module in that suite."""
    strays = [
        f"{path.relative_to(SERVICES)} imports {name}"
        for suite in ("api", "worker")
        for path in sorted((SERVICES / suite / "tests").glob("**/*.py"))
        for name in SIBLING_IMPORT.findall(path.read_text())
        if not (path.parent / f"{name}.py").exists()
        and not (SERVICES / suite / "tests" / f"{name}.py").exists()
    ]
    assert strays == []
