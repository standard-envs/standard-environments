"""Serialize one user's full-suite runs machine-wide.

The lock prevents cross-worktree process discovery from poisoning test results.
"""

import fcntl
import os
import subprocess
import sys
import time

LOCK_DIRECTORY = "/tmp"


def lock_path(*, uid: int | None = None) -> str:
    """Return the private suite-lock path for one operating-system user."""
    owner = os.geteuid() if uid is None else uid
    return os.path.join(LOCK_DIRECTORY, f"ge-full-suite-{owner}.lock")


def main() -> int:
    argv = sys.argv[1:]
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        print("usage: suite_lock.py -- command [args...]", file=sys.stderr)
        return 2
    path = lock_path()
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
        return subprocess.run(argv).returncode
    finally:
        os.close(fd)


if __name__ == "__main__":
    sys.exit(main())
