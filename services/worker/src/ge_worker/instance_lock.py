"""One worker per kind per work dir, enforced with an exclusive file lock.

Two workers polling the same kinds against one `.ge-data` both adopt every
RUNNING row (`store.adopt_running` has no lease filter) and race each other on
the job's local output tree; the loser records `output not materialised` on a
job that in fact succeeded (2026-09-14). The lock is per kind so a second pool
serving disjoint kinds can still share the host, which is the deployment shape
`WorkerSettings.kinds` was designed for.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from ge_worker.schema_gate import WorkerFailFast

LOCK_DIR_NAME = ".worker-locks"


class WorkerAlreadyRunning(WorkerFailFast):
    """Another worker process already serves this kind from this work dir."""

    def __init__(self, kind: str, path: Path, holder_pid: int | None) -> None:
        self.kind = kind
        self.path = path
        self.holder_pid = holder_pid
        holder = f"pid {holder_pid}" if holder_pid is not None else "another process"
        super().__init__(
            f"another worker ({holder}) already runs kind {kind!r} against {path}"
        )


@dataclass
class InstanceLocks:
    """Held file descriptors; the lock lives as long as they stay open."""

    paths: dict[str, Path] = field(default_factory=dict)
    _fds: dict[str, int] = field(default_factory=dict, repr=False)

    def release(self) -> None:
        for fd in self._fds.values():
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)
        self._fds.clear()


def lock_path(work_dir: Path, kind: str) -> Path:
    return Path(work_dir) / LOCK_DIR_NAME / f"{kind}.lock"


def _holder_pid(fd: int) -> int | None:
    try:
        raw = os.pread(fd, 64, 0).decode("ascii", "replace").strip()
        return int(raw) if raw else None
    except (OSError, ValueError):
        return None


def acquire_instance_locks(work_dir: Path, kinds: Iterable[str]) -> InstanceLocks:
    """Take every kind's lock or none; raise `WorkerAlreadyRunning` on contention."""
    lock_dir = Path(work_dir) / LOCK_DIR_NAME
    lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    locks = InstanceLocks()
    try:
        for kind in sorted(set(kinds)):
            path = lock_path(work_dir, kind)
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                holder = _holder_pid(fd)
                os.close(fd)
                raise WorkerAlreadyRunning(kind, path, holder) from None
            except OSError:
                os.close(fd)
                raise
            os.ftruncate(fd, 0)
            os.pwrite(fd, f"{os.getpid()}\n".encode("ascii"), 0)
            locks._fds[kind] = fd
            locks.paths[kind] = path
    except BaseException:
        locks.release()
        raise
    return locks


__all__ = [
    "LOCK_DIR_NAME",
    "InstanceLocks",
    "WorkerAlreadyRunning",
    "acquire_instance_locks",
    "lock_path",
]
