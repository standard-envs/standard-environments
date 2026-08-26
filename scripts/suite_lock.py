"""Serialize full-suite runs machine-wide.

Two overlapping full suites poison each other even on separate databases: the
worker tests spawn real ``ge_core.harbor_process`` children and the
adoption/reconciliation path can observe a concurrent run's processes
(``jobs == 2`` in test_ingest, four broken pushes in one evening). Until that
discovery is scoped per run, every ``make test-py`` — any worktree, any agent —
takes this blocking machine-wide lock first. Waiting is reported once so a
queued run is visibly queued, not hung.
"""

import fcntl
import os
import subprocess
import sys
import time

LOCK_PATH = "/tmp/ge-full-suite.lock"


def main() -> int:
    argv = sys.argv[1:]
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        print("usage: suite_lock.py -- command [args...]", file=sys.stderr)
        return 2
    fd = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o666)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(
                f"suite-lock: another full suite holds {LOCK_PATH}; waiting",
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
