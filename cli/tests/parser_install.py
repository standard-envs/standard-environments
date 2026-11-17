"""The one place a test run installs the polling parser when its packages are gone."""

from __future__ import annotations

import fcntl
import json
import subprocess
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[2] / "scripts/polling_guard/parser"


def ensure_parser_installed(package: Path) -> bool:
    """Run setup.sh when a dependency is missing; check and install under one lock."""
    declared = json.loads((package / "package.json").read_text())["dependencies"]
    with (package / "setup.sh").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if all(
            (package / "node_modules" / name / "package.json").is_file()
            for name in declared
        ):
            return False
        subprocess.run(["sh", str(package / "setup.sh")], check=True)
        return True


@pytest.fixture(scope="session")
def parser_setup() -> None:
    """Install the parser for a run outside the gate; the gate has already done so."""
    ensure_parser_installed(PACKAGE)
