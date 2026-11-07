"""Give each suite run a temp folder and one of ten lane slots.

The slot flock is the run's `gw<n>` database, and a waiter blocks on a release.
"""

import fcntl
import os
import pwd
import subprocess
import sys
from contextlib import suppress

# The account's home, not `$HOME`: a wrapper that moves `HOME` must not move the lock.
_CACHE = os.path.join(pwd.getpwuid(os.geteuid()).pw_dir, ".cache")
#: Fixed per user and blind to `TMPDIR`, so every worktree takes the same lock.
LOCK_DIRECTORY = os.path.join(_CACHE, "ge-gate")


def lock_path(*, uid: int | None = None) -> str:
    """Return the private suite-lock path for one operating-system user."""
    owner = os.geteuid() if uid is None else uid
    return os.path.join(LOCK_DIRECTORY, f"ge-full-suite-{owner}.lock")


#: How many runs may hold a lane at once. A gate takes one; a recording takes two.
SLOT_COUNT = 10


def _directory() -> str:
    """The private directory of the lane slots, following `lock_path`."""
    return os.path.dirname(lock_path())


def _waiters(admit: int) -> int:
    """How many runs are blocked on a lane, stored in the admit lock."""
    os.lseek(admit, 0, os.SEEK_SET)
    raw = os.read(admit, 32).strip()
    return int(raw) if raw.isdigit() else 0


def _set_waiters(admit: int, count: int) -> None:
    """Replace the waiter count; the caller holds the admit lock."""
    os.lseek(admit, 0, os.SEEK_SET)
    os.ftruncate(admit, 0)
    os.write(admit, str(count).encode())


def _signal(wake: int, count: int) -> None:
    """Wake `count` waiters; a full pipe already has a reader blocked on it."""
    try:
        os.write(wake, b"x" * count)
    except BlockingIOError:
        return


def _open_wake(path: str) -> tuple[int, int]:
    """A blocking read end and a nonblocking write end of the release fifo."""
    with suppress(FileExistsError):
        os.mkfifo(path, 0o600)
    os.chmod(path, 0o600)
    return os.open(path, os.O_RDWR), os.open(path, os.O_RDWR | os.O_NONBLOCK)


def _wait_release(read_fd: int) -> None:
    """Block until one released slot writes a byte. An empty read is ignored."""
    while True:
        try:
            if os.read(read_fd, 1):
                return
        except InterruptedError:
            continue


class HeldSlots:
    """The lane slots one run holds. `indexes` are its `gw<n>` worker ids."""

    def __init__(
        self, indexes: list[int], fds: list[int], admit: int, wake: int
    ) -> None:
        """Record the locked slots and the files that publish their release."""
        self.indexes = indexes
        self._fds = fds
        self._admit = admit
        self._wake = wake
        self._released = False

    def close(self) -> None:
        """Unlock the slots, wake a waiter for each, and close their files."""
        if not self._released:
            self._released = True
            fcntl.flock(self._admit, fcntl.LOCK_EX)
            try:
                for fd in self._fds:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                waiting = _waiters(self._admit)
                if waiting:
                    _signal(self._wake, min(len(self._fds), waiting))
            finally:
                fcntl.flock(self._admit, fcntl.LOCK_UN)
        for fd in (*self._fds, self._admit, self._wake):
            os.close(fd)


def acquire_slots(count: int) -> HeldSlots:
    """Take `count` lane slots, blocking on a release until that many are free.
    The indexes are the `gw<n>` identities, and two runs never share one."""
    if not 1 <= count <= SLOT_COUNT:
        raise ValueError(f"lane slots are 1..{SLOT_COUNT}")
    directory = _directory()
    os.makedirs(directory, mode=0o700, exist_ok=True)
    os.chmod(directory, 0o700)
    admit = _open(os.path.join(directory, "ge-lane-admit.lock"))
    wake_read, wake_write = _open_wake(os.path.join(directory, "ge-lane-wake.fifo"))
    slot_fds = [
        _open(os.path.join(directory, f"ge-lane-{index}.lock"))
        for index in range(SLOT_COUNT)
    ]
    announced = counted = False
    try:
        while True:
            fcntl.flock(admit, fcntl.LOCK_EX)
            if not counted:
                _set_waiters(admit, _waiters(admit) + 1)
                counted = True
            got: list[int] = []
            try:
                for index, fd in enumerate(slot_fds):
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue
                    got.append(index)
                    if len(got) == count:
                        _set_waiters(admit, _waiters(admit) - 1)
                        counted = False
                        fcntl.flock(admit, fcntl.LOCK_UN)
                        for unused, open_fd in enumerate(slot_fds):
                            if unused not in got:
                                os.close(open_fd)
                        os.close(wake_read)
                        return HeldSlots(
                            got, [slot_fds[index] for index in got], admit, wake_write
                        )
                for index in got:
                    fcntl.flock(slot_fds[index], fcntl.LOCK_UN)
            finally:
                if counted:
                    fcntl.flock(admit, fcntl.LOCK_UN)
            if not announced:
                print(
                    f"lane-slot: waiting for {count} free lane(s) of {SLOT_COUNT}",
                    file=sys.stderr,
                    flush=True,
                )
                announced = True
            _wait_release(wake_read)
    except BaseException:
        if counted:
            fcntl.flock(admit, fcntl.LOCK_EX)
            try:
                _set_waiters(admit, max(0, _waiters(admit) - 1))
            finally:
                fcntl.flock(admit, fcntl.LOCK_UN)
        for fd in (*slot_fds, admit, wake_read, wake_write):
            with suppress(OSError):
                os.close(fd)
        raise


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


class CloneLease:
    """Clone lock passed to the runner. Pytest releases it and takes it back after."""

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
    """Run the command after `--` on one lane slot, with `TMPDIR` set for it."""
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
    slots = acquire_slots(1)
    try:
        worker = f"gw{slots.indexes[0]}"
        return subprocess.run(
            argv,
            env=os.environ | {"TMPDIR": temp, "PYTEST_XDIST_WORKER": worker},
        ).returncode
    finally:
        slots.close()


if __name__ == "__main__":
    sys.exit(main())
