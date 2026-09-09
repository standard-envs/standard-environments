"""Stage central-registry images without lending pull credentials to tasks."""

from __future__ import annotations

import subprocess
import tempfile
from datetime import UTC, datetime, timedelta
from typing import Any

from ge_core.aws_batch.registry_credentials import refresh_token
from ge_core.models.sandbox_images import require_registry_digest


def stage_registry_images(
    images: dict[str, str], *, credentials: Any, repository: str
) -> None:
    for remote in images.values():
        require_registry_digest(remote, repository)
    host = repository.split("/", 1)[0]
    expires_at = datetime.min.replace(tzinfo=UTC)
    with tempfile.TemporaryDirectory(prefix="ge-registry-") as directory:
        docker = ["docker", "--config", directory]
        for local, remote in sorted(images.items()):
            if expires_at < datetime.now(UTC) + timedelta(minutes=10):
                token = refresh_token(credentials)
                expires_at = token.expires_at
                subprocess.run(
                    [
                        *docker,
                        "login",
                        "--username",
                        "oauth2accesstoken",
                        "--password-stdin",
                        host,
                    ],
                    input=token.value.encode(),
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=60,
                )
            subprocess.run(
                [*docker, "pull", "--quiet", remote], check=True, timeout=1800
            )
            if local != remote:
                subprocess.run([*docker, "tag", remote, local], check=True, timeout=60)
