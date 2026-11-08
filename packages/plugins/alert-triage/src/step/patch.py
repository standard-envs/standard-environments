"""An actor's patch, treated as untrusted data: checked for where it writes, then applied without running anything."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path, PurePosixPath

from ..graph.alert_triage.targets import Target
from .git import run

WORKFLOWS = ".github/workflows"


class PatchRefused(ValueError):
    """The patch writes somewhere it must not; the message says where."""


def staged_paths(clone_dir: Path) -> list[str]:
    """Every path the applied patch changed, as git reads the index (a rename is its two ends)."""
    out = run(clone_dir, "diff", "--cached", "--name-only", "-z", "--no-renames")
    return [path.decode(errors="replace") for path in out.split(b"\0") if path]


def check_paths(paths: Iterable[str], *, allow_workflows: bool) -> None:
    """Refuse a path under `.git`, one outside the repository, or one under the workflows folder
    unless the alert's plan affects it."""
    for path in paths:
        parts = PurePosixPath(path).parts
        if path.startswith("/") or "\\" in path or not parts or any(part in ("", ".", "..") for part in parts):
            raise PatchRefused(f"{path!r} is outside the repository")
        if any(part.lower() == ".git" for part in parts):
            raise PatchRefused(f"{path!r} is inside .git")
        if not allow_workflows and path.startswith(f"{WORKFLOWS}/"):
            raise PatchRefused(f"{path!r} is a workflow the alert's plan does not affect")


def affects_workflows(affected: Iterable[str]) -> bool:
    """Whether the decision's affected paths include a workflow."""
    return any(path.startswith(f"{WORKFLOWS}/") for path in affected)


def apply_patch(clone_dir: Path, patch: bytes, *, branch: str, title: str, target: Target, affected: list[str]) -> str:
    """Commit `patch` on a new `branch` from the default branch and return the commit; git runs no hook, and the
    paths it changed are checked before the commit, so nothing lands outside the repository or under `.git`."""
    run(clone_dir, "checkout", "-q", "-B", branch, f"origin/{target.default_branch}")
    try:
        run(clone_dir, "apply", "--index", "-", stdin=patch)
    except RuntimeError as unusable:
        raise PatchRefused(f"the patch does not apply ({unusable})") from unusable
    check_paths(staged_paths(clone_dir), allow_workflows=affects_workflows(affected))
    identity = ("-c", f"user.name={target.commit_name}", "-c", f"user.email={target.commit_email}")
    run(clone_dir, *identity, "commit", "--no-verify", "-q", "-m", title)
    return run(clone_dir, "rev-parse", "HEAD").decode().strip()
