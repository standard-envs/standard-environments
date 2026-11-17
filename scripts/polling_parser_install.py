"""The one installer of the polling parser's packages, shared by the gate and tests."""

from __future__ import annotations

import fcntl
import json
import subprocess
from pathlib import Path


def _complete(package: Path, declared: dict[str, str]) -> bool:
    """Whether the installed packages match the pinned versions and the lockfile."""
    installed, wanted = (
        package / "node_modules/.pnpm/lock.yaml",
        package / "pnpm-lock.yaml",
    )
    if not installed.is_file() or not wanted.is_file():
        return False
    if installed.read_bytes() != wanted.read_bytes():
        return False
    for name, version in declared.items():
        manifest = package / "node_modules" / name / "package.json"
        # A missing, cut-short or versionless manifest is not installed; a real fault
        # (permissions) then surfaces from setup.sh itself, which runs with check=True.
        try:
            if json.loads(manifest.read_text())["version"] != version:
                return False
        except (OSError, ValueError, KeyError, TypeError):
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
