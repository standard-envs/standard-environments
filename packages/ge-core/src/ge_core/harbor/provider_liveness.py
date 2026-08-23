"""Host Docker client context shared by Harbor and evidence liveness probes."""

from __future__ import annotations

import os
from collections.abc import Mapping

DOCKER_CLIENT_ENV_NAMES = (
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_TLS",
    "DOCKER_TLS_VERIFY",
    "DOCKER_CERT_PATH",
    "DOCKER_CONFIG",
)


def docker_client_environment(source: Mapping[str, str]) -> dict[str, str]:
    """Return only the client settings that select/authenticate Docker's daemon."""
    environment = {"PATH": source.get("PATH", os.defpath)}
    environment.update(
        {name: source[name] for name in DOCKER_CLIENT_ENV_NAMES if name in source}
    )
    return environment
