"""A fresh worktree on the bot's branch; actors edit, and code commits."""

import subprocess
from pathlib import Path

from ..targets import Target


def git(repo: Path, *args: str) -> str:
    """Run one git command in `repo` and return its stripped output."""
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if done.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {done.stderr.strip()}")
    return done.stdout.strip()


def git_bytes(repo: Path, *args: str) -> bytes:
    """Run one git command in `repo` and return its output untouched, as a patch must be."""
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True)
    if done.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {done.stderr.decode(errors='replace').strip()}")
    return done.stdout


def create_worktree(repo: Path, work_dir: Path, branch: str, target: Target) -> Path:
    """Add a worktree under the job's work folder, branched from the target's default branch."""
    path = work_dir / "worktree"
    git(repo, "worktree", "add", "-b", branch, str(path), f"origin/{target.default_branch}")
    return path


def commit_all(worktree: Path, message: str, target: Target) -> str | None:
    """Commit what an actor changed, with the target's identity and no hooks; None when nothing changed."""
    git(worktree, "add", "-A", "--", ".")
    if not git(worktree, "diff", "--cached", "--name-only"):
        return None
    git(
        worktree,
        "-c",
        f"user.name={target.commit_name}",
        "-c",
        f"user.email={target.commit_email}",
        "-c",
        "core.hooksPath=/dev/null",
        "commit",
        "--no-verify",
        "-m",
        message,
    )
    return git(worktree, "rev-parse", "HEAD")
