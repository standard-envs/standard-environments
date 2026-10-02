"""Shared registry policy for immutable sandbox workload images."""

import re
from dataclasses import dataclass

CENTRAL_REPOSITORY = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge"
#: Workload images are published for the Batch VMs; arm64 dev hosts run them emulated.
CENTRAL_REGISTRY_PLATFORM = "linux/amd64"


@dataclass(frozen=True)
class ImagePullPolicy:
    reference_source: str
    runtime_credential: str
    bootstrap_credential: str
    repository: str = CENTRAL_REPOSITORY


def require_registry_digest(reference: str, repository: str) -> str:
    if not re.fullmatch(
        re.escape(repository.rstrip("/"))
        + r"/[a-z0-9][a-z0-9/._-]*@sha256:[0-9a-f]{64}",
        reference,
    ):
        raise ValueError(f"image {reference!r} is not a pinned central registry image")
    return reference
