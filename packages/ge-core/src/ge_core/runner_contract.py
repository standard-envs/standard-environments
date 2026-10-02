"""The runner-image contract: what the image itself must supply, now that each
job ships its own ge-core (`runner_code`). Only a toolchain change moves it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path

from ge_core import runner_bootstrap
from ge_core.harbor.pin import PinUnreadable, harbor_pin

#: OCI label baked at build: the Harbor fork commit the image installs.
HARBOR_COMMIT_LABEL = "ge.harbor.commit"
#: OCI label baked at build: `requirements_digest` of the installed lock export.
REQUIREMENTS_LABEL = "ge.requirements"
#: OCI label baked at build: `bootstrap_ingredient()` of the entrypoint script.
BOOTSTRAP_LABEL = "ge.bootstrap"
#: OCI label for executable runner recipe inputs.
RECIPE_LABEL = "ge.recipe"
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


def bootstrap_ingredient() -> str:
    return hashlib.sha256(Path(runner_bootstrap.__file__).read_bytes()).hexdigest()[:16]


@lru_cache(maxsize=1)
def recipe_ingredient() -> str:
    """The image recipe pins the base, Docker plugins and deno."""
    root = repo_root()
    if root is None:
        raise ValueError("runner recipe requires a checkout or hosted metadata")
    recipe = (root / "images/batch-runner/Dockerfile").read_text()
    lines: list[str] = []
    catalog = False
    # Provider entrypoints affect runner bytes too; hashing only toolchain misses them.
    for line in recipe.splitlines():
        tokens = line.split()
        if tokens and tokens[0].upper() == "FROM":
            catalog = (
                len(tokens) >= 3
                and tokens[-2].upper() == "AS"
                and tokens[-1].lower() == "catalogsync"
            )
        if not catalog:
            lines.append(line)
    # Preserve literal heredoc content conservatively if the recipe gains one.
    if not any("<<" in line for line in lines):
        lines = [
            line
            for line in lines
            if line.strip()
            and (
                not line.lstrip().startswith("#")
                or re.match(r"\s*#\s*(syntax|escape|check)\s*=", line, re.IGNORECASE)
            )
        ]
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()[:16]


def hosted_metadata() -> dict[str, str]:
    """Read the descriptor baked alongside the hosted runner wheels."""
    path = os.environ.get("GE_RUNNER_METADATA")
    if not path:
        return {}
    metadata = json.loads(Path(path).read_text())
    if not isinstance(metadata, dict):
        raise ValueError("invalid hosted runner metadata")
    contract = metadata.get("contract")
    if not isinstance(contract, str) or not contract.strip():
        raise ValueError("invalid hosted runner metadata: contract is required")
    return metadata


@lru_cache(maxsize=1)
def requirements_ingredient() -> str | None:
    """This checkout's requirements digest, or `None` for a deployed install."""
    from ge_core.runner_code import export_requirements, requirements_digest

    root = repo_root()
    if root is None:
        return None
    try:
        return requirements_digest(export_requirements(root))
    except (OSError, subprocess.SubprocessError):
        return None


def contract_digest(
    *, harbor_commit: str, requirements: str, bootstrap: str, recipe: str = ""
) -> str:
    """The one derivation the worker and an image's labels both go through."""
    hasher = hashlib.sha256()
    hasher.update(f"harbor_commit={harbor_commit}\n".encode())
    hasher.update(f"requirements={requirements}\n".encode())
    hasher.update(f"bootstrap={bootstrap}\n".encode())
    if recipe:
        hasher.update(f"recipe={recipe}\n".encode())
    return hasher.hexdigest()[:16]


def runner_contract_digest() -> str | None:
    """This process's contract: the Harbor pin, its dependency lock and the
    bootstrap it expects; `None` when the lock cannot be read."""
    requirements = requirements_ingredient()
    if requirements is None:
        return None
    return contract_digest(
        harbor_commit=harbor_commit_ingredient(),
        requirements=requirements,
        bootstrap=bootstrap_ingredient(),
        recipe=recipe_ingredient(),
    )


def image_contract_digest(labels: Mapping[str, object]) -> str | None:
    """The contract a published image was built for, from its labels; `None`
    when any ingredient is missing, as on an image that still bakes code."""
    values = [
        labels.get(k)
        for k in (HARBOR_COMMIT_LABEL, REQUIREMENTS_LABEL, BOOTSTRAP_LABEL)
    ]
    if not all(isinstance(value, str) and value for value in values):
        return None
    harbor_commit, requirements, bootstrap = (str(value) for value in values)
    return contract_digest(
        harbor_commit=harbor_commit,
        requirements=requirements,
        bootstrap=bootstrap,
        recipe=str(labels.get(RECIPE_LABEL) or ""),
    )


def worker_runner_contract_digest() -> str | None:
    """`GE_RUNNER_CONTRACT` if a deploy set it, else this process's digest."""
    env = os.environ.get(_CONTRACT_ENV, "").strip()
    if env:
        return env
    metadata = hosted_metadata()
    return metadata["contract"] if metadata else runner_contract_digest()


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
    if worker_contract is None or image_contract == worker_contract:
        return None
    found = (
        "predates per-job runner code"
        if image_contract is None
        else f"has contract {image_contract}"
    )
    return (
        f"runner_image_behind_contract: {image_digest} {found} (commit "
        f"{source_commit or 'unknown'}, built {built_at or 'unknown'}), "
        f"worker wants {worker_contract}; "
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
    "BOOTSTRAP_LABEL",
    "REQUIREMENTS_LABEL",
    "RECIPE_LABEL",
    "recipe_ingredient",
    "hosted_metadata",
    "contract_digest",
    "contract_mismatch_reason",
    "bootstrap_ingredient",
    "harbor_commit_ingredient",
    "image_contract_digest",
    "repo_root",
    "requirements_ingredient",
    "runner_contract_digest",
    "worker_runner_contract_digest",
]
