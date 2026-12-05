"""Give each suite run a temp folder and one of ten lane slots.
A waiter blocks on a release or the holder's exit, and shares the legacy lock.
"""

import ctypes
import errno
import fcntl
import os
import pwd
import re
import select
import shlex
import signal
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from urllib.parse import unquote_plus

# The account's home, not `$HOME`: a wrapper that moves `HOME` must not move the lock.
_CACHE = os.path.join(pwd.getpwuid(os.geteuid()).pw_dir, ".cache")
#: Fixed per user and blind to `TMPDIR`, so every worktree takes the same lock.
LOCK_DIRECTORY = os.path.join(_CACHE, "ge-gate")


def lock_path(*, uid: int | None = None) -> str:
    """Return the private suite-lock path for one operating-system user."""
    owner = os.geteuid() if uid is None else uid
    return os.path.join(LOCK_DIRECTORY, f"ge-full-suite-{owner}.lock")


#: How many lanes may run at once. A gate takes one, and more when they are free.
SLOT_COUNT = 10
#: The database every slot holder runs on, one per account like the lock (`_u<euid>`),
#: so holding slot n owns its `_gw<n>`; `main` here and `bounded_suite.run` export it.
SLOT_DATABASE = "ge_test_slot"
#: The server a caller that names none gets: the default of `ge_api.testing`.
#: This file imports only the standard library, so it holds a copy that a test pins.
DEFAULT_TEST_URL = "postgresql+asyncpg://ge:ge@localhost:5432/ge_test"
#: The query keys that name a database: asyncpg reads `database`, psycopg `dbname`.
DATABASE_KEYS = frozenset({"database", "dbname"})
#: SQLAlchemy's URL grammar, as `ge_api.testing` parses it: server, /database, ?query.
#: A password may hold `#` or `?`, so the server part is kept exactly as written.
_URL = re.compile(r"([\w+]+://(?:[^:/]*(?::[^@]*)?@)?[^/?]*)(?:/[^?]*)?(\?.*)?", re.S)


def slot_environment(
    index: int, url: str | None = None, *, uid: int | None = None
) -> dict[str, str]:
    """What the holder of slot *index* exports: its worker id and the slot database of
    account *uid* (the lock's owner) on the server of the caller's *url*."""
    owner = os.geteuid() if uid is None else uid
    match = _URL.fullmatch(DEFAULT_TEST_URL if url is None else url)
    if match is None:
        raise ValueError("GE_API_TEST_DATABASE_URL is not a database URL")
    # The dialects apply the query after the path, so drop every key naming a database.
    pairs = (match[2] or "?")[1:].split("&")
    kept = [
        pair
        for pair in pairs
        if unquote_plus(pair.partition("=")[0]) not in DATABASE_KEYS
    ]
    query = "&".join(kept)
    slot = f"{match[1]}/{SLOT_DATABASE}_u{owner}{'?' + query if query else ''}"
    return {"PYTEST_XDIST_WORKER": f"gw{index}", "GE_API_TEST_DATABASE_URL": slot}


def _directory() -> str:
    """The private directory of the lane slots, following `lock_path`."""
    return os.path.dirname(lock_path())


def _alive(pid: int) -> bool:
    """Whether `pid` has not been reaped. A zombie still counts until it is."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _holder_pids(fds: list[int]) -> list[int]:
    """Pids written into slots this scan could not lock, without duplicates."""
    pids: list[int] = []
    for fd in fds:
        raw = os.pread(fd, 64, 0).strip()
        if raw.isdigit() and 0 < int(raw) < 2**31:
            pid = int(raw)
            if pid not in pids and pid != os.getpid():
                pids.append(pid)
    return pids


def _claim(fd: int, pid: int | None = None) -> None:
    """Record `pid` as the slot's holder so a waiter can watch its exit."""
    os.pwrite(fd, f"{os.getpid() if pid is None else pid:010d}".encode(), 0)


def note_holder(fd: int, pid: int) -> None:
    """Point waiters at `pid` while that process holds the slot."""
    admit = _open(os.path.join(_directory(), "ge-lane-admit.lock"))
    try:
        fcntl.flock(admit, fcntl.LOCK_EX)
        _claim(fd, pid)
    finally:
        fcntl.flock(admit, fcntl.LOCK_UN)
        os.close(admit)


def _stamp(wake: int) -> None:
    """Publish one release. Every armed waiter sees it; none of them consumes it."""
    os.lseek(wake, 0, os.SEEK_SET)
    os.write(wake, b"x")


def _lock_legacy(fd: int) -> None:
    """Hold the old suite lock shared, waiting while an older run holds it alone."""
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return
    except BlockingIOError:
        print(
            "lane-slot: waiting for the legacy suite lock", file=sys.stderr, flush=True
        )
    fcntl.flock(fd, fcntl.LOCK_SH)


class _ReleaseWatch:
    """One process's wait for a release write or for a holder to exit."""

    def __init__(self) -> None:
        """Start with nothing open."""
        self.kqueue: select.kqueue | None = None
        self.inotify: int | None = None
        self.pidfds: list[int] = []
        self.helper_fds: tuple[int, ...] = ()

    def close(self) -> None:
        """Close whatever the arm opened."""
        if self.kqueue is not None:
            self.kqueue.close()
            self.kqueue = None
        if self.inotify is not None:
            os.close(self.inotify)
            self.inotify = None
        for fd in self.pidfds:
            os.close(fd)
        self.pidfds.clear()

    def block(self) -> set[int]:
        """Wait for a release or exit and return any closed helper pipes."""
        while True:
            try:
                if self.kqueue is not None:
                    return {
                        event.ident
                        for event in self.kqueue.control(None, 1, None)
                        if event.filter == select.KQ_FILTER_READ
                        and event.flags & select.KQ_EV_EOF
                    }
                poller = select.poll()
                assert self.inotify is not None
                poller.register(self.inotify, select.POLLIN)
                for fd in self.pidfds:
                    poller.register(fd, select.POLLIN)
                for fd in self.helper_fds:
                    poller.register(fd, select.POLLHUP)
                return {
                    fd
                    for fd, events in poller.poll()
                    if fd in self.helper_fds and events & select.POLLHUP
                }
            except InterruptedError:
                continue


def _arm_kqueue(
    wake: int, pids: list[int], helper_fds: tuple[int, ...]
) -> _ReleaseWatch | None:
    """Watch the stamp and each holder. `None` means one holder is already gone."""
    watch = _ReleaseWatch()
    watch.kqueue = select.kqueue()
    vnode = select.kevent(
        wake,
        filter=select.KQ_FILTER_VNODE,
        flags=select.KQ_EV_ADD | select.KQ_EV_ENABLE | select.KQ_EV_CLEAR,
        fflags=select.KQ_NOTE_WRITE,
    )
    try:
        watch.kqueue.control([vnode], 0)
        for fd in helper_fds:
            watch.kqueue.control(
                [
                    select.kevent(
                        fd,
                        filter=select.KQ_FILTER_READ,
                        flags=select.KQ_EV_ADD | select.KQ_EV_ENABLE,
                    )
                ],
                0,
            )
        for pid in pids:
            watch.kqueue.control(
                [
                    select.kevent(
                        pid,
                        filter=select.KQ_FILTER_PROC,
                        flags=select.KQ_EV_ADD
                        | select.KQ_EV_ENABLE
                        | select.KQ_EV_ONESHOT,
                        fflags=select.KQ_NOTE_EXIT,
                    )
                ],
                0,
            )
    except OSError as exc:
        watch.close()
        if exc.errno == errno.ESRCH:
            return None
        raise
    return watch


#: Linux inotify bits: a write to the file, and the file itself going away.
_IN_MODIFY = 2
_IN_DELETE_SELF = 0x400


def _inotify_add(notify: int, path: str, mask: int) -> bool:
    """Add one inotify watch through libc. False when *path* is already gone."""
    library = ctypes.CDLL(None, use_errno=True)
    add = library.inotify_add_watch
    add.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32)
    add.restype = ctypes.c_int
    if add(notify, os.fsencode(path), mask) >= 0:
        return True
    error = ctypes.get_errno()
    if error == errno.ENOENT:
        return False
    raise OSError(error, os.strerror(error))


def _linux_inotify(path: str) -> int:
    """An inotify fd for writes to *path*, through public libc."""
    library = ctypes.CDLL(None, use_errno=True)
    init = library.inotify_init1
    init.argtypes = (ctypes.c_int,)
    init.restype = ctypes.c_int
    descriptor = init(os.O_CLOEXEC)
    if descriptor < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    if _inotify_add(descriptor, path, _IN_MODIFY):
        return descriptor
    os.close(descriptor)
    raise OSError(errno.ENOENT, "stamp is gone")


def _arm_linux(
    path: str,
    pids: list[int],
    helper_fds: tuple[int, ...] = (),
) -> _ReleaseWatch | None:
    """Watch the stamp, and each holder through a pidfd or `/proc`."""
    watch = _ReleaseWatch()
    watch.inotify = _linux_inotify(path)
    watch.helper_fds = helper_fds
    try:
        for pid in pids:
            try:
                # uv's Linux CPython omits it; treat that as the missing syscall.
                if (pidfd_open := getattr(os, "pidfd_open", None)) is None:
                    raise OSError(errno.ENOSYS, "os.pidfd_open is unavailable")
                watch.pidfds.append(pidfd_open(pid))
            except OSError as exc:
                if exc.errno != errno.ENOSYS:
                    raise
                if not _inotify_add(watch.inotify, f"/proc/{pid}", _IN_DELETE_SELF):
                    watch.close()
                    return None
    except OSError as exc:
        watch.close()
        if exc.errno in {errno.ESRCH, errno.EINVAL}:
            return None
        raise
    return watch


def _lock_waiter(fd: int) -> subprocess.Popen[bytes]:
    """Block in a child until `fd` locks, then exit so only that child drops it."""
    held = os.dup(fd)
    try:
        return subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import fcntl, sys\nfcntl.flock(int(sys.argv[1]), fcntl.LOCK_EX)\n",
                str(held),
            ],
            pass_fds=(held,),
            # This helper writes nothing. Its pipe closes when it exits.
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    finally:
        os.close(held)


def _stop_for_signal(signum: int, _frame: object) -> None:
    """Turn a stop signal into SystemExit so a queued run reaps its lock helpers."""
    raise SystemExit(128 + signum)


def _reap(
    waiters: dict[int, subprocess.Popen[bytes]],
    keep: set[int],
    closed_pipes: set[int] | None = None,
) -> None:
    """Reap exited helpers and stop any no longer needed."""
    for fd, proc in list(waiters.items()):
        exited = closed_pipes and _helper_exit_fd(proc) in closed_pipes
        if not exited and proc.poll() is None:
            if fd in keep:
                continue
            proc.kill()
        with proc:
            proc.wait()
        del waiters[fd]


def _helper_exit_fd(proc: subprocess.Popen[bytes]) -> int:
    """Return the pipe that closes on this lock helper's exit."""
    assert proc.stdout is not None
    return proc.stdout.fileno()


def _arm_release(
    wake: int,
    path: str,
    pids: list[int],
    helper_fds: tuple[int, ...] = (),
) -> _ReleaseWatch | None:
    """Arm a release watch. `None` means a holder already exited, so scan again."""
    if sys.platform == "linux":
        return _arm_linux(path, pids, helper_fds)
    return _arm_kqueue(wake, pids, helper_fds)


class HeldSlots:
    """The lane slots one run holds. `indexes` are its `gw<n>` worker ids."""

    def __init__(
        self, indexes: list[int], fds: list[int], admit: int, wake: int, legacy: int
    ) -> None:
        """Record the locked slots, the release stamp, and the shared legacy lock."""
        self.indexes = indexes
        self._fds = fds
        self._admit = admit
        self._wake = wake
        self._legacy = legacy
        self._released = False

    @property
    def inherited(self) -> tuple[int, ...]:
        """Slot and legacy descriptors a child keeps open after its parent dies."""
        return (*self._fds, self._legacy)

    def close(self) -> None:
        """Unlock the slots, wake every waiter, and drop the legacy share."""
        if not self._released:
            self._released = True
            fcntl.flock(self._admit, fcntl.LOCK_EX)
            try:
                for fd in self._fds:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                _stamp(self._wake)
            finally:
                fcntl.flock(self._admit, fcntl.LOCK_UN)
            fcntl.flock(self._legacy, fcntl.LOCK_UN)
        for fd in (*self._fds, self._admit, self._wake, self._legacy):
            os.close(fd)


def free_slots() -> int:
    """How many lane slots nobody holds now, which can be stale at once. The admission
    lock keeps a run's scan from reading this look as a holder it must wait on."""
    directory = _directory()
    admit = _open(os.path.join(directory, "ge-lane-admit.lock"))
    free = 0
    try:
        fcntl.flock(admit, fcntl.LOCK_EX)
        for index in range(SLOT_COUNT):
            slot = _open(os.path.join(directory, f"ge-lane-{index}.lock"))
            try:
                with suppress(BlockingIOError):
                    fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    free += 1
            finally:
                os.close(slot)
    finally:
        os.close(admit)
    return free


def acquire_slots(count: int, *, up_to: int = 0) -> HeldSlots:
    """Take `count` lane slots, waiting for a release or a holder's exit if it must, and
    any others up to `up_to` that are free now. Indexes are the `gw<n>` identities."""
    if not 1 <= count <= SLOT_COUNT:
        raise ValueError(f"lane slots are 1..{SLOT_COUNT}")
    most = min(max(count, up_to), SLOT_COUNT)
    directory = _directory()
    os.makedirs(directory, mode=0o700, exist_ok=True)
    os.chmod(directory, 0o700)
    legacy = _open(lock_path())
    try:
        _lock_legacy(legacy)
    except BaseException:
        os.close(legacy)
        raise
    admit = _open(os.path.join(directory, "ge-lane-admit.lock"))
    wake_path = os.path.join(directory, "ge-lane-wake.stamp")
    wake = _open(wake_path)
    slot_fds = [
        _open(os.path.join(directory, f"ge-lane-{index}.lock"))
        for index in range(SLOT_COUNT)
    ]
    announced = False
    waiters: dict[int, subprocess.Popen[bytes]] = {}
    # SIGHUP stops a queued run as SIGTERM does, unless the caller ignores it (`nohup`).
    stops: list[signal.Signals] = [signal.SIGTERM]
    if signal.getsignal(signal.SIGHUP) is not signal.SIG_IGN:
        stops.append(signal.SIGHUP)
    previous_stops = {signum: signal.getsignal(signum) for signum in stops}
    for signum in stops:
        signal.signal(signum, _stop_for_signal)
    try:
        try:
            while True:
                fcntl.flock(admit, fcntl.LOCK_EX)
                holding = True
                watch: _ReleaseWatch | None = None
                rescan = False
                try:
                    got: list[int] = []
                    for index, fd in enumerate(slot_fds):
                        try:
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            continue
                        got.append(index)
                        if len(got) == most:
                            break
                    if len(got) >= count:
                        for held in got:
                            _claim(slot_fds[held])
                        holding = False
                        fcntl.flock(admit, fcntl.LOCK_UN)
                        _reap(waiters, set())
                        for unused, open_fd in enumerate(slot_fds):
                            if unused not in got:
                                os.close(open_fd)
                        return HeldSlots(
                            got,
                            [slot_fds[index] for index in got],
                            admit,
                            wake,
                            legacy,
                        )
                    busy = [fd for index, fd in enumerate(slot_fds) if index not in got]
                    live = [pid for pid in _holder_pids(busy) if _alive(pid)]
                    # A live pid can be recycled, so every busy slot gets a helper.
                    # That helper is another process, so its exit cannot drop our lock.
                    _reap(waiters, set(busy))
                    # A helper shares its slot's lock, so the helpers on slots we took
                    # are stopped above before those slots go back, or one relocks them.
                    for index in got:
                        fcntl.flock(slot_fds[index], fcntl.LOCK_UN)
                    for fd in busy:
                        if fd not in waiters:
                            waiters[fd] = _lock_waiter(fd)
                    # A helper that already exited took that slot and released it.
                    # It is not in the exit watch, so scan again.
                    if any(proc.poll() is not None for proc in waiters.values()):
                        watch = None
                        rescan = True
                    else:
                        watch = _arm_release(
                            wake,
                            wake_path,
                            live,
                            tuple(_helper_exit_fd(proc) for proc in waiters.values()),
                        )
                        rescan = watch is None
                finally:
                    if holding:
                        fcntl.flock(admit, fcntl.LOCK_UN)
                if rescan:
                    if watch is not None:
                        watch.close()
                    continue
                if not announced:
                    print(
                        f"lane-slot: waiting for {count} free lane(s) of {SLOT_COUNT}",
                        file=sys.stderr,
                        flush=True,
                    )
                    announced = True
                assert watch is not None
                try:
                    closed_pipes = watch.block()
                finally:
                    watch.close()
                if closed_pipes:
                    _reap(waiters, set(waiters), closed_pipes)
        except BaseException:
            _reap(waiters, set())
            for fd in (*slot_fds, admit, wake, legacy):
                with suppress(OSError):
                    os.close(fd)
            raise
    finally:
        for signum, handler in previous_stops.items():
            signal.signal(signum, handler)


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


def _exported_clone_fds() -> tuple[int, int] | None:
    """The queue and lock descriptor numbers `clone_gate` exported, if it did."""
    try:
        queue, lock = (int(n) for n in os.environ[CLONE_FDS_ENV].split(","))
    except (KeyError, ValueError):
        return None
    return queue, lock


def inherited_clone_fds(path: str) -> tuple[int, int] | None:
    """The queue and lock descriptors `clone_gate` left open for *path*; `None` if they
    are missing or open other files, so the gate keeps the clone throughout."""
    fds = _exported_clone_fds()
    if fds and _same_file(fds[0], path + ".queue") and _same_file(fds[1], path):
        return fds
    return None


def clone_handoff() -> tuple[list[str], tuple[int, ...]]:
    """The runner flag and descriptors that pass this process's clone lock to a stage
    it starts; both empty when `clone_gate` did not start this process."""
    path = os.environ.get(CLONE_LOCK_ENV)
    if path and (fds := inherited_clone_fds(path)):
        return ["--clone-lock", path], fds
    return [], ()


class CloneLease:
    """Clone lock passed to the runner, which releases it; the gate retakes it."""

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


def retake_clone() -> None:
    """Take back the clone lock the runner released on the descriptors `clone_gate`
    exported, refusing as `acquire` does; do nothing when it exported none."""
    path = os.environ.get(CLONE_LOCK_ENV)
    if path and (fds := _exported_clone_fds()):
        lease = CloneLease(path, fds)
        try:
            lease.acquire()
        finally:
            lease.close()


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


def serial_options(options: str) -> str:
    """*options* without an xdist worker count, which would start a pool per slot."""
    kept: list[str] = []
    words = iter(shlex.split(options))
    for word in words:
        if word in {"-n", "--numprocesses"}:
            next(words, None)
        elif not re.fullmatch(r"-n=?\w+|--numprocesses=.*", word):
            kept.append(word)
    return shlex.join(kept)


# uv run options whose next argument is a value, not the command. `-n` is absent:
# on uv it means `--no-cache` and takes nothing.
_UV_VALUED = frozenset(
    {
        "--with",
        "-w",
        "--with-editable",
        "--with-requirements",
        "--project",
        "--directory",
        "--python",
        "-p",
        "--package",
        "--env-file",
        "--extra",
        "--no-extra",
        "--group",
        "--no-group",
        "--only-group",
        "--no-editable-package",
        "--index",
        "--default-index",
        "--index-url",
        "-i",
        "--extra-index-url",
        "--find-links",
        "-f",
        "--index-strategy",
        "--keyring-provider",
        "--upgrade-package",
        "-P",
        "--upgrade-group",
        "--resolution",
        "--prerelease",
        "--prerelease-package",
        "--fork-strategy",
        "--exclude-newer",
        "--exclude-newer-package",
        "--no-sources-package",
        "--reinstall-package",
        "--link-mode",
        "--config-setting",
        "-C",
        "--config-settings-package",
        "--no-build-isolation-package",
        "--no-build-package",
        "--no-binary-package",
        "--cache-dir",
        "--refresh-package",
        "--python-platform",
        "--allow-insecure-host",
        "--color",
        "--config-file",
    }
)


def _command_after_uv(argv: list[str]) -> list[str]:
    """The command after `uv run`, skipping uv's own options."""
    rest = argv[2:]
    while rest and rest[0].startswith("-"):
        if rest[0] == "--":
            return rest[1:]
        name, separator, _value = rest[0].partition("=")
        rest = rest[1:] if separator or name not in _UV_VALUED else rest[2:]
    return rest


def _runs_pytest(argv: list[str]) -> bool:
    """Whether *argv* starts pytest, where `-n` would spawn workers beyond the slot."""
    if len(argv) >= 2 and Path(argv[0]).name == "uv" and argv[1] == "run":
        return _runs_pytest(_command_after_uv(argv))
    if not argv:
        return False
    if Path(argv[0]).name == "pytest":
        return True
    return (
        len(argv) >= 3
        and Path(argv[0]).name.startswith("python")
        and argv[1:3] == ["-m", "pytest"]
    )


def _one_worker(argv: list[str]) -> list[str]:
    """Drop an explicit xdist pool so the one slot stays one worker."""
    if not _runs_pytest(argv):
        return argv
    if len(argv) >= 2 and Path(argv[0]).name == "uv" and argv[1] == "run":
        command = _command_after_uv(argv)
        head = argv[: len(argv) - len(command)]
        return head + shlex.split(serial_options(shlex.join(command)))
    return shlex.split(serial_options(shlex.join(argv)))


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
        # The command holds the slot whatever it is, as with `gw<n>`;
        # the Zero gate is no pytest.
        caller = os.environ.get("GE_API_TEST_DATABASE_URL")
        env = os.environ | {"TMPDIR": temp} | slot_environment(slots.indexes[0], caller)
        if "PYTEST_ADDOPTS" in env:
            env["PYTEST_ADDOPTS"] = serial_options(env["PYTEST_ADDOPTS"])
        return subprocess.run(
            _one_worker(argv),
            env=env,
            pass_fds=slots.inherited,
        ).returncode
    finally:
        slots.close()


if __name__ == "__main__":
    sys.exit(main())
