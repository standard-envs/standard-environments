"""The runner-image contract (426): the worker-to-VM manifest schema plus the
Harbor pin, baked as labels at build and compared at readiness. Source bytes
are not part of it, so a merge that leaves the boundary alone never blocks a lane.
"""

from __future__ import annotations

import hashlib
import logging
import os
import subprocess
from collections.abc import Mapping
from pathlib import Path

from ge_core.gcp_batch.manifest import MANIFEST_SCHEMA_LABEL, manifest_schema_hash
from ge_core.harbor.pin import PinUnreadable, harbor_pin

#: OCI label baked at build: `runner_contract_digest()` of the building process.
RUNNER_CONTRACT_LABEL = "ge.runner_contract"
#: OCI label baked at build: the Harbor fork commit the image installs.
HARBOR_COMMIT_LABEL = "ge.harbor.commit"
#: A readiness poll must not add a registry round trip per call.
READINESS_CACHE_TTL_SECONDS = 60.0
#: Set by a deploy to override the computed digest (233c-2).
_CONTRACT_ENV = "GE_RUNNER_CONTRACT"
_GIT_TIMEOUT_SECONDS = 5.0
logger = logging.getLogger(__name__)


def repo_root(cwd: Path | None = None) -> Path | None:
    """The checkout `cwd` (default: this file's directory) belongs to, or
    `None` for a deployed install with no `.git` -- never raises."""
    candidate = cwd or Path(__file__).resolve().parent
    try:
        result = subprocess.run(
            ["git", "-C", str(candidate), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return Path(result.stdout.strip())


def harbor_commit_ingredient() -> str:
    """What the image's `ge.harbor.commit` label carries for this pin: the fork
    commit, else the version identity, else `unpinned`."""
    try:
        pin = harbor_pin()
    except PinUnreadable:
        return "unpinned"
    return pin.commit or pin.identity


def contract_digest(*, manifest_schema: str, harbor_commit: str) -> str:
    """The one derivation both sides use; truncated like `manifest_schema_hash`."""
    hasher = hashlib.sha256()
    hasher.update(f"manifest_schema={manifest_schema}\n".encode())
    hasher.update(f"harbor_commit={harbor_commit}\n".encode())
    return hasher.hexdigest()[:16]


def runner_contract_digest() -> str:
    """This process's contract: the schema it sends across the boundary and
    the Harbor pin it installed."""
    return contract_digest(
        manifest_schema=manifest_schema_hash(),
        harbor_commit=harbor_commit_ingredient(),
    )


def image_contract_digest(labels: Mapping[str, object]) -> str | None:
    """The contract a published image was built for, from the labels it
    carries; `None` when either ingredient label is missing."""
    schema = labels.get(MANIFEST_SCHEMA_LABEL)
    commit = labels.get(HARBOR_COMMIT_LABEL)
    if not isinstance(schema, str) or not isinstance(commit, str):
        return None
    if not schema or not commit:
        return None
    return contract_digest(manifest_schema=schema, harbor_commit=commit)


def worker_runner_contract_digest() -> str | None:
    """`GE_RUNNER_CONTRACT` if a deploy set it, else this process's digest."""
    env = os.environ.get(_CONTRACT_ENV, "").strip()
    if env:
        return env
    return runner_contract_digest()


def contract_unknown_side(
    *, image_contract: str | None, worker_contract: str | None
) -> str | None:
    """`"worker"` or `"image"` -- whichever digest is unavailable to compare,
    for a one-line INFO log; `None` when both sides are known."""
    if worker_contract is None:
        return "worker"
    if image_contract is None:
        return "image"
    return None


def contract_mismatch_reason(
    *,
    image_digest: str,
    image_contract: str | None,
    worker_contract: str | None,
    source_commit: str | None,
    built_at: str | None,
    configured_reference: str | None = None,
    reference_setting: str | None = None,
) -> str | None:
    """`runner_image_behind_contract`, or `None`; a digest-pinned reference
    also names the setting to repoint, since a rebuild alone won't repair it."""
    if (
        worker_contract is None
        or image_contract is None
        or image_contract == worker_contract
    ):
        return None
    return (
        f"runner_image_behind_contract: {image_digest} has contract "
        f"{image_contract} (commit {source_commit or 'unknown'}, built "
        f"{built_at or 'unknown'}), worker wants {worker_contract}; "
        "rebuild with `make build-batch-runner`"
        + (
            f"; then point {reference_setting} at the newly pushed image"
            if configured_reference and "@sha256:" in configured_reference
            else ""
        )
    )


__all__ = [
    "HARBOR_COMMIT_LABEL",
    "READINESS_CACHE_TTL_SECONDS",
    "RUNNER_CONTRACT_LABEL",
    "contract_digest",
    "contract_mismatch_reason",
    "contract_unknown_side",
    "harbor_commit_ingredient",
    "image_contract_digest",
    "repo_root",
    "runner_contract_digest",
    "worker_runner_contract_digest",
]
