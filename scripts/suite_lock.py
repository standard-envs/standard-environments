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


#: Where `clone_gate` leaves the clone lock's path and open descriptors for its gate.
CLONE_LOCK_ENV = "GE_PRE_PUSH_CLONE_LOCK"
CLONE_FDS_ENV = "GE_PRE_PUSH_CLONE_FDS"


def _waiting(turn: int) -> bool:
    """Whether a run holds *turn*, which a queued run does until it has the lock."""
    try:
        fcntl.flock(turn, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    fcntl.flock(turn, fcntl.LOCK_UN)
    return False


def _wait_turn(turn: int) -> None:
    """Wait until the queued run holds its lock and releases *turn*."""
    fcntl.flock(turn, fcntl.LOCK_EX)
    fcntl.flock(turn, fcntl.LOCK_UN)


def _legacy_owner_live(fd: int) -> bool:
    """Whether the PID an older hook's shlock left in the lock file still runs."""
    owner = os.pread(fd, 64, 0).strip()
    if not (owner.isdigit() and 0 < int(owner) < 2**31):
        return False
    try:
        os.kill(int(owner), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _same_file(fd: int, path: str) -> bool:
    """Whether *fd* is open on the file now at *path*."""
    try:
        held, named = os.fstat(fd), os.stat(path)
    except OSError:
        return False
    return (held.st_dev, held.st_ino) == (named.st_dev, named.st_ino)


def inherited_clone_fds(path: str) -> tuple[int, int] | None:
    """The queue and lock descriptors `clone_gate` left open for *path*; `None` if they
    are missing or open other files, so the gate keeps the clone throughout."""
    try:
        queue, lock = (int(n) for n in os.environ[CLONE_FDS_ENV].split(","))
    except (KeyError, ValueError):
        return None
    return (
        (queue, lock)
        if _same_file(queue, path + ".queue") and _same_file(lock, path)
        else None
    )


def clone_handoff() -> tuple[list[str], tuple[int, ...]]:
    """The runner flag and descriptors that pass this process's clone lock to a stage
    it starts; both empty when `clone_gate` did not start this process."""
    path = os.environ.get(CLONE_LOCK_ENV)
    if path and (fds := inherited_clone_fds(path)):
        return ["--clone-lock", path], fds
    return [], ()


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
        return _waiting(self._turn)

    def release(self) -> None:
        """Let go of the lock without closing it."""
        fcntl.flock(self._lock, fcntl.LOCK_UN)

    def wait_turn(self) -> None:
        """Wait for the queued run to take the lock; it releases its turn then."""
        _wait_turn(self._turn)

    def step_aside(self) -> None:
        """Let the queued run take the lock, then wait for it to finish."""
        self.release()
        self.wait_turn()
        self.acquire()

    def close(self) -> None:
        """Release everything this lock holds."""
        os.close(self._lock)
        os.close(self._turn)


class CloneLease:
    """The clone lock `clone_gate` passed to the runner as open descriptors, yielded
    between chunks the way the suite lock is."""

    def __init__(self, path: str, fds: tuple[int, int]) -> None:
        """Open the turn file a waiting push announces itself on."""
        self.path, self.fds, self._turn = path, fds, _open(path + ".turn")

    @classmethod
    def inherited(cls, path: str) -> "CloneLease | None":
        """The lease on the descriptors `clone_gate` left for *path*, if it did."""
        fds = inherited_clone_fds(path)
        return cls(path, fds) if fds else None

    def queued(self) -> bool:
        """Whether another push waits for this clone."""
        return _waiting(self._turn)

    def release(self) -> None:
        """Let go of the clone, lock before queue, keeping the descriptors open."""
        for fd in reversed(self.fds):
            fcntl.flock(fd, fcntl.LOCK_UN)

    def wait_turn(self) -> None:
        """Wait for the queued push to take the clone."""
        _wait_turn(self._turn)

    def acquire(self) -> None:
        """Retake the clone, holding the turn while it waits so the owner yields back;
        refuse if the lock file was replaced or an older hook owns it now."""
        fcntl.flock(self._turn, fcntl.LOCK_EX)
        try:
            for fd in self.fds:
                fcntl.flock(fd, fcntl.LOCK_EX)
        finally:
            fcntl.flock(self._turn, fcntl.LOCK_UN)
        if not _same_file(self.fds[1], self.path) or _legacy_owner_live(self.fds[1]):
            raise RuntimeError("pre-push: the clone lock changed hands; push again")

    def close(self) -> None:
        """Close the turn file; the inherited lock descriptors stay open."""
        os.close(self._turn)


class HeldLocks:
    """A push's clone lease and the suite lock, yielded and retaken as one, clone first
    as every gate takes them."""

    def __init__(self, host: SuiteLock, clone: CloneLease) -> None:
        """Order the held locks as they are acquired."""
        self._members: tuple[SuiteLock | CloneLease, ...] = (clone, host)

    def queued(self) -> bool:
        """Whether another run waits on either lock."""
        return any(member.queued() for member in self._members)

    def step_aside(self) -> None:
        """Release both locks, let each queued run take its turn, then retake both."""
        for member in reversed(self._members):
            member.release()
        for member in self._members:
            member.wait_turn()
        for member in self._members:
            member.acquire()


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
    turn: int | None = None
    try:
        # Legacy shlock cleanup may unlink its path; upgraded hooks keep a stable inode.
        for name in (path + ".queue", path):
            fd = _open(name)
            descriptors.append(fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if turn is None:
                    print(
                        f"pre-push: waiting for verification gate: {name}",
                        file=sys.stderr,
                    )
                    # Held until this push has the clone (exec closes it), so the
                    # running gate can see that it is wanted.
                    turn = _open(path + ".turn")
                    fcntl.flock(turn, fcntl.LOCK_EX)
                fcntl.flock(fd, fcntl.LOCK_EX)
        if parent_pid is not None and os.getppid() != parent_pid:
            if manifest is not None:
                with suppress(FileNotFoundError):
                    os.unlink(manifest)
            return 0
        if _legacy_owner_live(fd):
            print(
                "pre-push: live legacy shlock gate; retry after it exits",
                file=sys.stderr,
            )
            return 1
        os.ftruncate(fd, 0)
        for descriptor in descriptors:
            os.set_inheritable(descriptor, True)
        os.environ[CLONE_LOCK_ENV] = path
        os.environ[CLONE_FDS_ENV] = ",".join(map(str, descriptors))
        os.execvp(command[0], command)
    finally:
        for descriptor in [*descriptors, *([] if turn is None else [turn])]:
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
