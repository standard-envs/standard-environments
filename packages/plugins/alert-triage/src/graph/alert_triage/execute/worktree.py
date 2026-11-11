"""A fresh worktree on the fix branch; actors edit, and code commits."""

import subprocess
from pathlib import Path

from ..targets import Target


def git(repo: Path, *args: str) -> str:
    """Run one git command in `repo` and return its stripped output."""
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if done.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {done.stderr.strip()}")
    return done.stdout.strip()


def create_worktree(repo: Path, work_dir: Path, branch: str, target: Target) -> Path:
    """Add a worktree under the job's work folder on the bot branch: from that branch when an earlier run
    pushed it (Run again continues its pull request), else from the target's default branch."""
    path = work_dir / "worktree"
    pushed = f"origin/{branch}"
    start = pushed if git(repo, "branch", "-r", "--list", pushed) else f"origin/{target.default_branch}"
    git(repo, "worktree", "add", "-b", branch, str(path), start)
    return path


def commit_all(worktree: Path, message: str) -> str | None:
    """Commit what an actor changed as HOME's git identity (the signed-in account), with no commit hooks;
    None when nothing changed."""
    git(worktree, "add", "-A", "--", ".")
    if not git(worktree, "diff", "--cached", "--name-only"):
        return None
    git(worktree, "-c", "core.hooksPath=/dev/null", "commit", "--no-verify", "-m", message)
    return git(worktree, "rev-parse", "HEAD")
