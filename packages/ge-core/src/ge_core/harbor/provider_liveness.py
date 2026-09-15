"""Host Docker client context shared by Harbor and evidence liveness probes."""

from __future__ import annotations

import os
import threading
from collections.abc import Mapping
from types import MappingProxyType

DOCKER_CLIENT_ENV_NAMES = (
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_TLS",
    "DOCKER_TLS_VERIFY",
    "DOCKER_CERT_PATH",
    "DOCKER_CONFIG",
    "DOCKER_DEFAULT_PLATFORM",
)


_environment_lock = threading.Lock()
_environment_snapshot: Mapping[str, str] | None = None


def docker_client_environment() -> dict[str, str]:
    """Return a copy of the process's first Docker client environment snapshot."""
    global _environment_snapshot
    if _environment_snapshot is None:
        with _environment_lock:
            if _environment_snapshot is None:
                source = os.environ
                environment = {"PATH": source.get("PATH", os.defpath)}
                environment.update(
                    {
                        name: source[name]
                        for name in DOCKER_CLIENT_ENV_NAMES
                        if name in source
                    }
                )
                _environment_snapshot = MappingProxyType(environment)
    return dict(_environment_snapshot)


def _reset_docker_client_environment_for_testing() -> None:
    """Reset process state between tests; production never selects a snapshot."""
    global _environment_snapshot
    with _environment_lock:
        _environment_snapshot = None
