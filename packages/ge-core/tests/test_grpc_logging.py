"""Each service quiets gRPC's info logs before any of its modules can import grpc."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

SERVICES = ["ge_worker", "ge_api", "ge_orchestrator"]
PROBE = (
    "import os, sys\n"
    "seen = []\n"
    "class _Watch:\n"
    '    """Record GRPC_VERBOSITY when grpc first loads; never change the import."""\n'
    "    def find_spec(self, name, path, target=None):\n"
    '        """Return None so the normal import machinery carries on."""\n'
    "        if name == 'grpc' and not seen:\n"
    "            seen.append(os.environ.get('GRPC_VERBOSITY'))\n"
    "sys.meta_path.insert(0, _Watch())\n"
    "import {package}\n"
    "import grpc\n"
    "print(os.environ.get('GRPC_VERBOSITY'), seen[0] if seen else 'grpc-not-loaded')\n"
)


def _import_only(package: str, **env: str) -> str:
    """Import `package` in a subprocess; report verbosity at import and grpc load."""
    clean = {k: v for k, v in os.environ.items() if k != "GRPC_VERBOSITY"}
    result = subprocess.run(
        [sys.executable, "-c", PROBE.format(package=package)],
        env={**clean, **env},
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    return result.stdout.strip()


@pytest.mark.parametrize("package", SERVICES)
def test_the_package_sets_error_verbosity_before_grpc_loads(package: str) -> None:
    """The worker logged fork_posix info lines on each subprocess (2026-09-28)."""
    assert _import_only(package) in {"ERROR ERROR", "ERROR grpc-not-loaded"}


@pytest.mark.parametrize("package", SERVICES)
def test_an_exported_verbosity_still_wins(package: str) -> None:
    """A GRPC_VERBOSITY the operator exported is not overwritten."""
    assert _import_only(package, GRPC_VERBOSITY="DEBUG") in {
        "DEBUG DEBUG",
        "DEBUG grpc-not-loaded",
    }
