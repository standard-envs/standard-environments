"""233a: what commit this worker's ge-core was built from, for runner-image
provenance -- informational surfacing only, never a launch refusal.
"""

from __future__ import annotations

import functools
import logging
import os
import re
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

_TIMEOUT_SECONDS = 5.0
_SOURCE_COMMIT_ENV = "GE_SOURCE_COMMIT"
#: cwd is keyed as a string ("" for None) so the process-lifetime caches
#: below can use plain functools.lru_cache (Path isn't reliably hashable
#: the same way across call sites; str is).
_NO_CWD = ""
#: 233a review round 3 #2: a plausible git commit -- short or full hex sha.
_COMMIT_PATTERN = re.compile(r"^[0-9a-fA-F]{7,64}$")


def validate_commit(value: object) -> str | None:
    """A 7-64 char hex string, lowercased, or `None` for anything else
    (wrong type, NUL byte, garbage) -- never reaches a git call unvalidated."""
    if not isinstance(value, str) or not _COMMIT_PATTERN.fullmatch(value):
        return None
    return value.lower()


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
    """233a review #5: cached per (env, cwd) for the process lifetime -- git
    probes are blocking subprocesses, not a per-launch cost."""
    return _worker_source_commit_cached(
        os.environ.get(_SOURCE_COMMIT_ENV, "").strip(),
        str(cwd) if cwd is not None else _NO_CWD,
    )


@functools.cache
def _worker_source_commit_cached(env: str, cwd_key: str) -> str | None:
    if env:
        return env.lower()
    checkout = checkout_dir(Path(cwd_key) if cwd_key else None)
    if checkout is None:
        return None
    result = _run_git(checkout, "rev-parse", "HEAD")
    if result is None or result.returncode != 0:
        return None
    return result.stdout.strip().lower() or None


def is_ancestor(
    candidate: str, descendant: str, *, cwd: Path | None = None
) -> bool | None:
    """233a review #5: cached per (candidate, descendant, cwd) -- the same
    pair is asked on every `_runner_image()` call for a long-lived process."""
    return _is_ancestor_cached(
        candidate, descendant, str(cwd) if cwd is not None else _NO_CWD
    )


@functools.cache
def _is_ancestor_cached(candidate: str, descendant: str, cwd_key: str) -> bool | None:
    checkout = checkout_dir(Path(cwd_key) if cwd_key else None)
    if checkout is None:
        return None
    result = _run_git(checkout, "merge-base", "--is-ancestor", candidate, descendant)
    if result is None or result.returncode not in (0, 1):
        return None
    return result.returncode == 0


def clear_caches() -> None:
    """Test-only: reset the process-lifetime caches between test cases."""
    _worker_source_commit_cached.cache_clear()
    _is_ancestor_cached.cache_clear()


def provenance_warning(
    image_commit: str | None, worker_commit: str | None, *, cwd: Path | None = None
) -> str | None:
    """233a (rescoped, never a refusal): one line naming both commits when
    `image_commit` is proven not an ancestor of `worker_commit`; else `None`.
    233a review round 3 #2: both are validated here too, so no unvalidated
    value ever reaches `is_ancestor`'s git call, regardless of caller."""
    image_commit = validate_commit(image_commit)
    worker_commit = validate_commit(worker_commit)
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
    "clear_caches",
    "is_ancestor",
    "provenance_warning",
    "validate_commit",
    "worker_source_commit",
]
