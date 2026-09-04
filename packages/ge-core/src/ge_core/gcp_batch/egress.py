"""Harbor's egress-control sidecar, pre-staged from our registry.

Harbor builds `harbor-prebuilt:harbor-docker-egress-control-sidecar--<hash>`
from a Docker Hub base when a task's network policy is not `public`; the VM
stages our build under that exact name so the build step finds it present."""

from __future__ import annotations

from pathlib import Path

from harbor.environments.docker.docker import DockerEnvironment
from harbor.environments.docker.utils import (
    _compute_image_name,
    docker_build_context_hash,
)

#: Batch VMs are x86_64; the hash covers the platform.
VM_PLATFORM = "linux/amd64"


def sidecar_context_path() -> Path:
    """The pinned Harbor's sidecar build context (gost.yaml, entrypoint, script)."""
    return Path(DockerEnvironment._EGRESS_CONTROL_SIDECAR_CONTEXT_PATH)


def sidecar_local_name(platform: str = VM_PLATFORM) -> str:
    """The content-addressed name Harbor will look for before building."""
    context = sidecar_context_path()
    key = docker_build_context_hash(
        context=context,
        dockerfile_path=context / "Dockerfile",
        build_args={},
        platform=platform,
    )
    return _compute_image_name(
        DockerEnvironment._EGRESS_CONTROL_SIDECAR_DOCKER_NAME, key
    )
