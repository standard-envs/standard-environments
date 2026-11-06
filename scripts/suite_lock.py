"""Serialize one user's full-suite runs machine-wide, and give each run a temp folder.

The lock prevents cross-worktree process discovery from poisoning test results.
"""

import fcntl
import os
import pwd
import subprocess
import sys
import time
from contextlib import suppress

# The account's home, not `$HOME`: a wrapper that moves `HOME` must not move the lock.
_CACHE = os.path.join(pwd.getpwuid(os.geteuid()).pw_dir, ".cache")
#: Fixed per user and blind to `TMPDIR`, so every worktree takes the same lock.
LOCK_DIRECTORY = os.path.join(_CACHE, "ge-gate")


def lock_path(*, uid: int | None = None) -> str:
    """Return the private suite-lock path for one operating-system user."""
    owner = os.geteuid() if uid is None else uid
    return os.path.join(LOCK_DIRECTORY, f"ge-full-suite-{owner}.lock")


def turn_path() -> str:
    """The lock a run holds while it queues for the suite lock, so a long holder
    can see it is wanted."""
    return lock_path().removesuffix(".lock") + ".turn"


def _open(path: str) -> int:
    """Open one of the private lock files, creating its folder and file 0600."""
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.fchmod(fd, 0o600)
    return fd


class SuiteLock:
    """The suite lock, taken in turn: a run queues on the turn lock, so the holder
    of a long recording can step aside between its chunks."""

    def __init__(self) -> None:
        """Open both lock files; nothing is held yet."""
        self._lock = _open(lock_path())
        self._turn = _open(turn_path())

    def acquire(self) -> None:
        """Wait for the suite lock behind any run already queued."""
        try:
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            pass
        print(
            f"suite-lock: another full suite holds {lock_path()}; waiting",
            file=sys.stderr,
        )
        started = time.monotonic()
        fcntl.flock(self._turn, fcntl.LOCK_EX)
        fcntl.flock(self._lock, fcntl.LOCK_EX)
        fcntl.flock(self._turn, fcntl.LOCK_UN)
        print(
            f"suite-lock: acquired after {time.monotonic() - started:.0f}s",
            file=sys.stderr,
        )

    def queued(self) -> bool:
        """Whether another run waits for the lock this one holds."""
        try:
            fcntl.flock(self._turn, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(self._turn, fcntl.LOCK_UN)
        return False

    def step_aside(self) -> None:
        """Let the queued run take the lock, then wait for it to finish."""
        fcntl.flock(self._lock, fcntl.LOCK_UN)
        # The queued run releases its turn once it holds the lock.
        fcntl.flock(self._turn, fcntl.LOCK_EX)
        fcntl.flock(self._turn, fcntl.LOCK_UN)
        self.acquire()

    def close(self) -> None:
        """Release everything this lock holds."""
        os.close(self._lock)
        os.close(self._turn)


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


def clone_gate(
    path: str,
    command: list[str],
    *,
    parent_pid: int | None = None,
    manifest: str | None = None,
) -> int:
    """Queue a gate on its clone's kernel lock, retaining ownership across exec."""
    descriptors: list[int] = []
    announced = False
    try:
        # Legacy shlock cleanup may unlink its path; upgraded hooks keep a stable inode.
        for name in (path + ".queue", path):
            fd = _open(name)
            descriptors.append(fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if not announced:
                    print(
                        f"pre-push: waiting for verification gate: {name}",
                        file=sys.stderr,
                    )
                    announced = True
                fcntl.flock(fd, fcntl.LOCK_EX)
        if parent_pid is not None and os.getppid() != parent_pid:
            if manifest is not None:
                with suppress(FileNotFoundError):
                    os.unlink(manifest)
            return 0
        owner = os.read(fd, 64).strip()
        if owner.isdigit() and 0 < int(owner) < 2**31:
            live = True
            try:
                os.kill(int(owner), 0)
            except ProcessLookupError:
                live = False
            except PermissionError:
                pass
            if live:
                print(
                    "pre-push: live legacy shlock gate; retry after it exits",
                    file=sys.stderr,
                )
                return 1
        os.ftruncate(fd, 0)
        for descriptor in descriptors:
            os.set_inheritable(descriptor, True)
        os.execvp(command[0], command)
    finally:
        for descriptor in descriptors:
            os.close(descriptor)
    return 1


def main() -> int:
    """Run the command after `--` under the lock, with `TMPDIR` set for it."""
    argv = sys.argv[1:]
    if argv and argv[0] == "--clone-lock":
        if len(argv) < 6 or argv[4] != "--" or not argv[2].isdigit():
            print(
                "usage: suite_lock.py --clone-lock path hook-pid manifest "
                "-- command [args...]",
                file=sys.stderr,
            )
            return 2
        return clone_gate(argv[1], argv[5:], parent_pid=int(argv[2]), manifest=argv[3])
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        print("usage: suite_lock.py -- command [args...]", file=sys.stderr)
        return 2
    temp = make_gate_temp_dir()
    lock = SuiteLock()
    try:
        lock.acquire()
        return subprocess.run(argv, env=os.environ | {"TMPDIR": temp}).returncode
    finally:
        lock.close()


if __name__ == "__main__":
    sys.exit(main())
