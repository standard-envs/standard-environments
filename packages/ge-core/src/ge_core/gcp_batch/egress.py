"""Harbor's egress-control sidecar, pre-staged from our registry.

Harbor builds `harbor-prebuilt:harbor-docker-egress-control-sidecar--<hash>`
from a Docker Hub base when a task's network policy is not `public`; the VM
stages our build under that exact name so the build step finds it present."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from harbor.environments.docker.docker import DockerEnvironment
from harbor.environments.docker.utils import (
    _compute_image_name,
    docker_build_context_hash,
)

#: Batch VMs are x86_64; the hash covers the platform.
VM_PLATFORM = "linux/amd64"


def sidecar_context_path() -> Path:
    """The pinned Harbor's sidecar build context (allowlist, entrypoint, scripts)."""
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


def canonical_image_name(ref: str) -> str:
    """Normalize a Docker reference for reserved-name comparison: strips a
    docker.io/index.docker.io prefix and an official image's library/ prefix,
    lower-cases the registry/repository but leaves the tag or digest as-is."""
    at = ref.rfind("@")
    colon = ref.rfind(":")
    slash = ref.rfind("/")
    if at != -1:
        repo, suffix = ref[:at], ref[at:]
    elif colon != -1 and colon > slash:
        repo, suffix = ref[:colon], ref[colon:]
    else:
        repo, suffix = ref, ""
    for prefix in ("docker.io/", "index.docker.io/"):
        if repo.startswith(prefix):
            repo = repo[len(prefix) :]
            break
    if repo.startswith("library/") and repo.count("/") == 1:
        repo = repo[len("library/") :]
    return repo.lower() + suffix


def require_workload_image_names(references: Iterable[str]) -> None:
    reserved = canonical_image_name(sidecar_local_name())
    collisions = sorted(
        ref for ref in references if canonical_image_name(ref) == reserved
    )
    if collisions:
        raise ValueError(
            "task images collide with a reserved platform image: "
            + ", ".join(collisions)
        )
