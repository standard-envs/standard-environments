"""The one installer of the polling parser's packages, shared by the gate and tests."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

#: The checkout-local record Bun tools share with lane-ready (rex-agent-teams).
RECEIPT = "node_modules/.bun-install-receipt.json"
#: An exact release, as the dependency policy allows it after any `npm:<name>@`.
EXACT = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?")


def _digest(path: Path) -> str:
    """The SHA-256 of a file's exact bytes."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _state(package: Path) -> dict[str, object]:
    """The receipt the installed tree earns: input hashes and each required direct
    package; raises when one is missing or off its exact pin."""
    manifest = json.loads((package / "package.json").read_text())
    required = manifest.get("devDependencies", {}) | manifest.get("dependencies", {})
    packages = {}
    for name, spec in required.items():
        if name in manifest.get("optionalDependencies", {}):
            continue
        installed = json.loads(
            (package / "node_modules" / name / "package.json").read_text()
        )
        actual = {"name": installed["name"], "version": installed["version"]}
        wanted, version = name, spec
        if spec.startswith("npm:"):
            wanted, _, version = spec[4:].rpartition("@")
        if EXACT.fullmatch(version) and actual != {"name": wanted, "version": version}:
            raise ValueError(f"{name} is pinned to {spec} but {actual} is installed")
        packages[name] = actual
    config = package / "bunfig.toml"
    return {
        "schema": 1,
        "manifest": _digest(package / "package.json"),
        "lock": _digest(package / "bun.lock"),
        "config": _digest(config) if config.exists() else None,
        "packages": packages,
    }


def _complete(package: Path) -> bool:
    """Whether the receipt setup recorded still matches the inputs and the installed
    direct packages; a missing, unreadable or stale receipt is not installed."""
    try:
        saved = json.loads((package / RECEIPT).read_text())
        return saved == _state(package) and type(saved["schema"]) is int
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def record(package: Path) -> None:
    """Replace the receipt atomically once setup's install has passed its pin check."""
    state = _state(package)
    fd, temporary = tempfile.mkstemp(dir=package / "node_modules", suffix=".tmp")
    with os.fdopen(fd, "w") as file:
        json.dump(state, file, sort_keys=True)
    os.replace(temporary, package / RECEIPT)


def ensure_parser_installed(package: Path) -> bool:
    """Run setup.sh when a dependency is missing or stale, checking under one lock."""
    with (package / "setup.sh").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if _complete(package):
            return False
        subprocess.run(["sh", str(package / "setup.sh")], check=True)
        return True


if __name__ == "__main__":
    # setup.sh's last step, so a plain `sh setup.sh` records the receipt too.
    try:
        record(Path(sys.argv[1]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise SystemExit(f"polling parser setup: {error}") from None
