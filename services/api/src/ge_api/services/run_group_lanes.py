"""Server-owned readiness for benchmark execution lanes (Ticket 161.A)."""

from __future__ import annotations

import asyncio
import os
import shutil

from ge_api.services.jobs import JobSubmissionRefused
from ge_core.harbor.provider_liveness import docker_client_environment

_DOCKER_TIMEOUT_SECONDS = 5.0


async def require_local_docker() -> None:
    """Refuse unless the configured Docker client can reach its daemon."""
    environment = docker_client_environment()
    executable = shutil.which("docker", path=environment.get("PATH", os.defpath))
    if executable is None:
        raise JobSubmissionRefused(
            "Local Docker is unavailable: Docker CLI is not installed; "
            "install and start Docker"
        )
    try:
        process = await asyncio.create_subprocess_exec(
            executable,
            "info",
            "--format",
            "{{json .ServerVersion}}",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=environment,
        )
        stdout, stderr = await asyncio.wait_for(
            process.communicate(), timeout=_DOCKER_TIMEOUT_SECONDS
        )
    except OSError as exc:
        raise JobSubmissionRefused(
            "Local Docker is unavailable: cannot start Docker CLI; "
            "reinstall or repair Docker"
        ) from exc
    except TimeoutError as exc:
        process.kill()
        await process.communicate()
        raise JobSubmissionRefused(
            "Local Docker is unavailable: Docker daemon did not respond; start Docker"
        ) from exc
    if process.returncode != 0 or not stdout.strip():
        detail = stderr.decode(errors="replace").strip().splitlines()
        suffix = f" ({detail[-1][:160]})" if detail else ""
        raise JobSubmissionRefused(
            "Local Docker is unavailable: Docker daemon is not running or reachable; "
            f"start Docker{suffix}"
        )
