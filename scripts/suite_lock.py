"""Serialize one user's full-suite runs machine-wide, and give each run a temp folder.

The lock prevents cross-worktree process discovery from poisoning test results.
"""

import fcntl
import os
import pwd
import subprocess
import sys
import time

# The account's home, not `$HOME`: a wrapper that moves `HOME` must not move the lock.
_CACHE = os.path.join(pwd.getpwuid(os.geteuid()).pw_dir, ".cache")
#: Fixed per user and blind to `TMPDIR`, so every worktree takes the same lock.
LOCK_DIRECTORY = os.path.join(_CACHE, "ge-gate")


def lock_path(*, uid: int | None = None) -> str:
    """Return the private suite-lock path for one operating-system user."""
    owner = os.geteuid() if uid is None else uid
    return os.path.join(LOCK_DIRECTORY, f"ge-full-suite-{owner}.lock")


def gate_temp_dir(worktree: str | None = None) -> str:
    """Where a suite started from *worktree* keeps its throwaway files: named for the
    worktree's folder, or the gate folder the caller already runs in."""
    # Two checkouts with one folder name share this folder, as every process shares
    # the OS temp folder: pytest numbers its trees and `tempfile` names are random.
    root = os.path.join(_CACHE, "ge-gate-tmp")
    inherited = os.path.abspath(os.environ.get("TMPDIR") or os.sep)
    if worktree is None and os.path.dirname(inherited) == root:
        return inherited
    return os.path.join(
        root, os.path.basename(os.path.abspath(worktree or os.getcwd()))
    )


def make_gate_temp_dir(worktree: str | None = None) -> str:
    """Create the gate's temp folder for *worktree*, private to this user whatever the
    umask, and return it; a folder an older run left open to others is closed."""
    path = gate_temp_dir(worktree)
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def main() -> int:
    """Run the command after `--` under the lock, with `TMPDIR` set for it."""
    argv = sys.argv[1:]
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        print("usage: suite_lock.py -- command [args...]", file=sys.stderr)
        return 2
    path = lock_path()
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    temp = make_gate_temp_dir()
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(
                f"suite-lock: another full suite holds {path}; waiting",
                file=sys.stderr,
            )
            started = time.monotonic()
            fcntl.flock(fd, fcntl.LOCK_EX)
            print(
                f"suite-lock: acquired after {time.monotonic() - started:.0f}s",
                file=sys.stderr,
            )
        return subprocess.run(argv, env=os.environ | {"TMPDIR": temp}).returncode
    finally:
        os.close(fd)


if __name__ == "__main__":
    sys.exit(main())
