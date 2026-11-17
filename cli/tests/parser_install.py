"""The one place a test run installs the polling parser when its packages are gone."""

from __future__ import annotations

import fcntl
import json
import subprocess
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[2] / "scripts/polling_guard/parser"


def _complete(package: Path, declared: dict[str, str]) -> bool:
    """Whether every declared dependency is installed at its pinned version."""
    for name, version in declared.items():
        manifest = package / "node_modules" / name / "package.json"
        if (
            not manifest.is_file()
            or json.loads(manifest.read_text())["version"] != version
        ):
            return False
    return True


def ensure_parser_installed(package: Path) -> bool:
    """Run setup.sh when a dependency is missing or stale, checking under one lock."""
    declared = json.loads((package / "package.json").read_text())["dependencies"]
    with (package / "setup.sh").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if _complete(package, declared):
            return False
        subprocess.run(["sh", str(package / "setup.sh")], check=True)
        return True


@pytest.fixture(scope="session")
def parser_setup() -> None:
    """Install the parser for a run outside the gate; the gate has already done so."""
    ensure_parser_installed(PACKAGE)
