"""Shared registry policy for immutable sandbox workload images."""

import re
from dataclasses import dataclass

CENTRAL_REPOSITORY = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge"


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
