"""Each service quiets gRPC's info logs before any of its modules can import grpc."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

SERVICES = ["ge_worker", "ge_api", "ge_orchestrator"]
PROBE = (
    "import os, sys; import {package}; "
    "print(os.environ.get('GRPC_VERBOSITY'), 'grpc' in sys.modules)"
)


def _import_only(package: str, **env: str) -> str:
    """Import `package` in a fresh subprocess; report verbosity and if grpc loaded."""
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
    assert _import_only(package) == "ERROR False"


@pytest.mark.parametrize("package", SERVICES)
def test_an_exported_verbosity_still_wins(package: str) -> None:
    """A GRPC_VERBOSITY the operator exported is not overwritten."""
    assert _import_only(package, GRPC_VERBOSITY="DEBUG") == "DEBUG False"
