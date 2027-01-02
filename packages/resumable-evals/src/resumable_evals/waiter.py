"""Event waits that run inside the environment (Linux), copied in like the relay.

``waiter.py pids TIMEOUT NEED:PID,PID... ...`` exits 0 once, in every group, NEED of
its pids have exited (pidfd events). ``waiter.py file TIMEOUT PATH REGEX`` exits 0
once PATH matches REGEX, re-reading it only on inotify events in its directory. Both
exit 1 at TIMEOUT. Standard library only; ``pids`` needs Python 3.9
(``os.pidfd_open``)."""

from __future__ import annotations  # runs on the image's Python, 3.8 included

import ctypes
import errno
import os
import re
import select
import struct
import sys
import time

# inotify(7) event bits: the file was created, written, renamed in or its writer closed
# it.
IN_MODIFY, IN_CLOSE_WRITE, IN_MOVED_TO, IN_CREATE = 0x2, 0x8, 0x80, 0x100
IN_MOVE_SELF = 0x800  # the watched directory itself was moved
IN_DONT_FOLLOW = 0x2000000  # watch a symlink itself, not what it points to
IN_IGNORED = 0x8000  # the kernel dropped a watch (its directory was removed)


def wait_pids(deadline: float, groups: list[tuple[int, list[int]]]) -> bool:
    """Wait until each group has ``need`` exited pids; a pid already gone counts as
    exited, and so does one missing from a group shorter than ``need`` (it exited
    before the listing)."""
    if sys.platform != "linux" or sys.version_info < (3, 9):
        sys.exit("waiter: waiting for processes needs Linux pidfds and Python 3.9+")
    poller = select.poll()
    owner: dict[int, int] = {}  # pidfd -> group index
    left = [min(need, len(pids)) for need, pids in groups]
    for i, (_, pids) in enumerate(groups):
        for pid in pids:
            try:
                fd = os.pidfd_open(pid)
            except ProcessLookupError:
                left[i] -= 1
                continue
            owner[fd] = i
            poller.register(fd, select.POLLIN)
    while any(n > 0 for n in left):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        # Review, shown invalid: poll() takes a float of milliseconds on every Python
        # the waiter supports (checked on 3.9 and 3.15), so no int() is needed.
        for fd, _ in poller.poll(remaining * 1000):
            poller.unregister(fd)
            os.close(fd)
            left[owner.pop(fd)] -= 1
    return True


def _nearest(path: str) -> str:
    """The nearest existing directory holding ``path``."""
    d = os.path.dirname(path)
    while not os.path.isdir(d):
        d = os.path.dirname(d)
    return d


def wait_file(deadline: float, path: str, pattern: str) -> bool:
    """Wait until ``path`` matches ``pattern``; a missing file, or a missing directory
    on its path, does not match yet: its nearest existing ancestor is watched."""
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
    if fd < 0:
        sys.exit(f"waiter: inotify: {os.strerror(ctypes.get_errno())}")
    mask = IN_MODIFY | IN_CLOSE_WRITE | IN_MOVED_TO | IN_CREATE | IN_MOVE_SELF
    here = os.path.abspath(path)
    watched: tuple[str, ...] = ()  # the directories watched with the full mask
    wds: set[int] = set()  # every watch held: the nearest directories and ancestors
    regex = re.compile(pattern)
    while True:  # each pass watches, reads the file once, then waits for the next event
        # Review, shown invalid: a directory watch reports IN_MODIFY and IN_CLOSE_WRITE
        # for the files in it (inotify(7)), so a write to an existing file wakes it.
        # the path's directory, and the directory of the file a symlink resolves to
        dirs = tuple(dict.fromkeys(map(_nearest, (here, os.path.realpath(here)))))
        if dirs != watched:  # a directory or link target changed: watch the new ones
            chain = []
            for nearest in dirs:
                # the ancestors only for their own moves, which tell the nearest nothing
                chain.append((nearest, mask))
                d = nearest
                while d != os.path.dirname(d):
                    d = os.path.dirname(d)
                    chain.append((d, IN_MOVE_SELF))
            # a symlink on the path, swapped for another, tells its old target nothing
            chain += [
                (d, IN_MOVE_SELF | IN_DONT_FOLLOW)
                for d, _ in chain
                if os.path.islink(d)
            ]
            # one add per inode: a second add of a directory would replace its mask
            want: dict[tuple[str, int], int] = {}  # (path, IN_DONT_FOLLOW or 0) -> bits
            for d, bits in chain:
                key = (d, bits & IN_DONT_FOLLOW)
                want[key] = want.get(key, 0) | bits
            for (d, _), bits in want.items():
                wd = libc.inotify_add_watch(fd, d.encode(), bits)
                if wd < 0:
                    break
                wds.add(wd)
            else:
                watched = dirs
                continue  # look again: a directory made before the watch sent no event
            if watched != dirs:
                if ctypes.get_errno() == errno.ENOENT:  # gone since isdir: look again
                    continue
                sys.exit(f"waiter: inotify on {d}: {os.strerror(ctypes.get_errno())}")
        try:
            with open(path, errors="replace") as f:
                if regex.search(f.read()):
                    return True
        except FileNotFoundError:
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
            return False
        header = struct.calcsize("iIII")
        while True:  # drain the batch of events
            try:
                # a read size, not a limit: the loop reads until the batch is drained
                batch = os.read(fd, 65536)
            except BlockingIOError:
                break
            if len(batch) < header:
                break
            at = 0
            while at + header <= len(batch):
                wd, event, _, name_len = struct.unpack_from("iIII", batch, at)
                # watch the path again: a directory on it is gone or moved elsewhere
                if event & (IN_IGNORED | IN_MOVE_SELF):
                    watched = ()
                if event & IN_MOVE_SELF:  # the moved tree's events no longer concern us
                    for held in wds:
                        libc.inotify_rm_watch(fd, held)
                    wds.clear()
                at += header + name_len


def main(argv: list[str]) -> int:
    """Run the wait ``argv`` names; 0 when it happened, 1 at its timeout."""
    mode, deadline = argv[0], time.monotonic() + float(argv[1])
    if mode == "pids":
        groups = []
        for spec in argv[2:]:
            need, pids = spec.split(":")
            groups.append((int(need), [int(p) for p in pids.split(",") if p]))
        return 0 if wait_pids(deadline, groups) else 1
    if mode == "file":
        return 0 if wait_file(deadline, argv[2], argv[3]) else 1
    sys.exit(f"waiter: unknown mode {mode!r}")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
