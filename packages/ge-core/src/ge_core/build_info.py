"""233a: what commit this worker's ge-core was built from, for runner-image
provenance -- informational surfacing only, never a launch refusal.
"""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

_TIMEOUT_SECONDS = 5.0
_SOURCE_COMMIT_ENV = "GE_SOURCE_COMMIT"


def _run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    """`None` on any failure to even run git -- never raises."""
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def checkout_dir(cwd: Path | None = None) -> Path | None:
    """The git checkout backing this install, or `None` for a deployed worker
    with no `.git` (a wheel install has nothing to walk ancestry against)."""
    candidate = cwd or Path(__file__).resolve().parent
    result = _run_git(candidate, "rev-parse", "--git-dir")
    return candidate if result is not None and result.returncode == 0 else None


def worker_source_commit(*, cwd: Path | None = None) -> str | None:
    """`GE_SOURCE_COMMIT` env if set, else `git rev-parse HEAD` of the
    installed checkout, else `None` (a deployed worker with neither)."""
    env = os.environ.get(_SOURCE_COMMIT_ENV, "").strip()
    if env:
        return env.lower()
    checkout = checkout_dir(cwd)
    if checkout is None:
        return None
    result = _run_git(checkout, "rev-parse", "HEAD")
    if result is None or result.returncode != 0:
        return None
    return result.stdout.strip().lower() or None


def is_ancestor(
    candidate: str, descendant: str, *, cwd: Path | None = None
) -> bool | None:
    """Whether `candidate` is an ancestor of `descendant` in the local checkout;
    `None` when there is none, or either commit is unknown to it."""
    checkout = checkout_dir(cwd)
    if checkout is None:
        return None
    result = _run_git(checkout, "merge-base", "--is-ancestor", candidate, descendant)
    if result is None or result.returncode not in (0, 1):
        return None
    return result.returncode == 0


def provenance_warning(
    image_commit: str | None, worker_commit: str | None, *, cwd: Path | None = None
) -> str | None:
    """233a (rescoped, never a refusal): one line naming both commits when
    `image_commit` is proven not an ancestor of `worker_commit`; else `None`."""
    if (
        worker_commit is None
        or image_commit is None
        or image_commit == worker_commit
        or is_ancestor(image_commit, worker_commit, cwd=cwd) is not False
    ):
        return None  # unknown, matching, an ancestor, or inconclusive -- silent
    return (
        f"runner image built from {image_commit}, which is not an ancestor of "
        f"worker commit {worker_commit}"
    )


__all__ = [
    "checkout_dir",
    "is_ancestor",
    "provenance_warning",
    "worker_source_commit",
]
