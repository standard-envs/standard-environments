"""233c: the runner-image contract as one digest, baked at build and compared
at readiness; a checkout-less worker's `GE_RUNNER_CONTRACT` ships in 233c-2.
"""

from __future__ import annotations

import hashlib
import logging
import os
import subprocess
from pathlib import Path

from ge_core.gcp_batch.manifest import manifest_schema_hash
from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS
from ge_core.harbor.pin import PinUnreadable, harbor_pin

#: OCI label baked at build: `runner_contract_digest()` of the checkout that
#: built the image.
RUNNER_CONTRACT_LABEL = "ge.runner_contract"
#: A readiness poll must not add a registry round trip per call.
READINESS_CACHE_TTL_SECONDS = 60.0
#: Set by a deploy for a worker with no checkout to hash from (233c-2).
_CONTRACT_ENV = "GE_RUNNER_CONTRACT"
_GIT_TIMEOUT_SECONDS = 5.0
logger = logging.getLogger(__name__)
#: Checkouts already reported as missing a contract path (INFO once each).
_INCOMPLETE_LOGGED: set[str] = set()

#: Content-hashed, relative to the repo root. `manifest.py`'s own object-path
#: helpers (`manifest_object` et al.) aren't covered by `manifest_schema_hash()`.
_DIRECT_AGENT_SOURCE_PATHS = tuple(
    sorted(
        {
            "packages/ge-core/src/ge_core/harbor/custom_agents.py",
            "packages/ge-core/src/ge_core/harbor/source_identity.py",
            "packages/ge-core/src/ge_core/harbor/pin.py",
            "packages/ge-core/src/ge_core/benchmark_agents/model.py",
            "packages/ge-core/src/ge_core/benchmark_agents/artifacts.py",
            "packages/ge-core/src/ge_core/scrubber.py",
            "packages/ge-core/src/ge_core/sensitive-key-policy.json",
            *(
                f"packages/ge-core/src/ge_core/{path}"
                for binding in CUSTOM_AGENT_BINDINGS
                for path in binding.direct_source_paths
            ),
        }
    )
)

#: The VM publishes live steps itself (414): the tail, fold, and file contract
#: it runs are part of what the image does.
_LIVE_PATHS = tuple(
    f"packages/ge-core/src/ge_core/{name}"
    for name in (
        "live/native_tail.py",
        "live/publisher.py",
        "live/watcher.py",
        "live/cost.py",
        "live/vm.py",
        "live_relay.py",
        "gcp_batch/objects.py",
        "live_trajectory.py",
        "native_projection_registry.py",
        "codex_projection.py",
        "codex_exec_projection.py",
        "goose_projection.py",
        "claude_code_projection.py",
        "grok_build_projection.py",
        "universal_projection.py",
        "harness_shapes.py",
    )
)

CONTRACT_PATHS: tuple[str, ...] = (
    "images/batch-runner/Dockerfile",
    "packages/ge-core/src/ge_core/gcp_batch/runner.py",
    "packages/ge-core/src/ge_core/aws_batch/runner.py",
    "packages/ge-core/src/ge_core/adapters/local_runner.py",
    "packages/ge-core/src/ge_core/gcp_batch/manifest.py",
    *_LIVE_PATHS,
    *_DIRECT_AGENT_SOURCE_PATHS,
)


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


def _harbor_pin_ingredient() -> str:
    """The Harbor pin as read from installed metadata -- agrees at build and
    run time by construction, since both call the same function."""
    try:
        return harbor_pin().identity
    except PinUnreadable:
        return "unpinned"


def runner_contract_digest(root: Path) -> str:
    """sha256 of `CONTRACT_PATHS`' raw bytes under `root`, plus
    `manifest_schema_hash()` and the Harbor pin; truncated like its sibling."""
    hasher = hashlib.sha256()
    for rel in CONTRACT_PATHS:
        hasher.update(rel.encode())
        hasher.update((root / rel).read_bytes())
    hasher.update(manifest_schema_hash().encode())
    hasher.update(_harbor_pin_ingredient().encode())
    return hasher.hexdigest()[:16]


def worker_runner_contract_digest() -> str | None:
    """This worker's own contract digest: `GE_RUNNER_CONTRACT` if a deploy
    set it, else computed from an auto-detected checkout, else `None`."""
    env = os.environ.get(_CONTRACT_ENV, "").strip()
    if env:
        return env
    root = repo_root()
    if root is None:
        return None
    try:
        return runner_contract_digest(root)
    except OSError as exc:  # sparse or foreign checkout: unknown, never a refusal
        if str(root) not in _INCOMPLETE_LOGGED:
            _INCOMPLETE_LOGGED.add(str(root))
            logger.info("runner contract unknown: %s lacks %s", root, exc.filename)
        return None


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
    "CONTRACT_PATHS",
    "READINESS_CACHE_TTL_SECONDS",
    "RUNNER_CONTRACT_LABEL",
    "contract_mismatch_reason",
    "contract_unknown_side",
    "repo_root",
    "runner_contract_digest",
    "worker_runner_contract_digest",
]
