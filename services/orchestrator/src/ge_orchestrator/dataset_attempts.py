"""Heartbeat, cancel flag, run lock and work-dir locking for dataset attempts."""

from __future__ import annotations

import asyncio
import fcntl
import functools
import logging
import os
import re
import shutil
import threading
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from datetime import timedelta
from pathlib import Path
from time import monotonic
from time import time as _now
from uuid import uuid4

from temporalio import activity
from temporalio.exceptions import ApplicationError

from ge_api.services.harbor_dataset_curate import MANIFEST_NAME, CurationRefused

_log = logging.getLogger(__name__)

#: Well inside the workflow's heartbeat timeout, so a live attempt never lapses.
_HEARTBEAT_INTERVAL = timedelta(seconds=30)

#: Set when the activity is cancelled, so its thread work stops at a safe point.
_ATTEMPT_CANCELLED: ContextVar[threading.Event | None] = ContextVar(
    "attempt_cancelled", default=None
)

#: An attempt's work dir beside its envelope; an older release's has no suffix.
_WORK_DIR = re.compile(r"\..+\.(?:curating|revalidating)(?P<attempt>-[0-9a-f]{12})?")
#: An older release took no lock, and none of its attempts outlives this.
_LEGACY_WORK_DIR_AGE = timedelta(hours=25)

#: A run's attempt lock beside its envelope; it exists while an attempt holds it.
_RUN_LOCK = re.compile(r"\..+\.attempt\.lock")
#: How long an attempt waits for an earlier attempt of its run before it fails.
_ATTEMPT_LOCK_WAIT = timedelta(minutes=30)
#: How often a waiting attempt tries the run lock again.
_ATTEMPT_LOCK_POLL = timedelta(seconds=1)
#: The final error an attempt fails with once that wait runs out.
_ATTEMPT_LOCK_TIMEOUT = "dataset_attempt_lock_timeout"


class _RunLock:
    """A held run lock, released by whichever ends last: the attempt or a thread
    it started. A cancelled attempt's thread keeps running, so it keeps the lock."""

    def __init__(self, path: Path, descriptor: int) -> None:
        """Own `descriptor`, already locked, with the attempt as its one holder."""
        self._path = path
        self._descriptor = descriptor
        self._holders = 1
        self._mutex = threading.Lock()

    def hold(self) -> bool:
        """Add a holder; False once released, so late work is not counted."""
        with self._mutex:
            if self._holders == 0:
                return False
            self._holders += 1
            return True

    def release(self) -> None:
        """Drop a holder; the last one unlinks the lock file, then unlocks it."""
        with self._mutex:
            self._holders -= 1
            if self._holders:
                return
        # Unlinked while still locked: an attempt that opened this inode and then
        # locks it finds the name gone or renewed, and opens the name again.
        with suppress(FileNotFoundError):
            os.unlink(self._path)
        os.close(self._descriptor)


#: The run lock the current attempt holds, seen by the threads it starts.
_ATTEMPT_LOCK: ContextVar[_RunLock | None] = ContextVar("attempt_lock", default=None)


class _AttemptThreads(ThreadPoolExecutor):
    """A loop's default executor, under which work an attempt hands to a thread
    holds that attempt's run lock until the work returns."""

    def submit[**P, T](
        self, fn: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
    ) -> Future[T]:
        """Submit `fn`, holding the caller's run lock, if any, until it returns."""
        lock = _ATTEMPT_LOCK.get()
        if lock is None or not lock.hold():
            return super().submit(fn, *args, **kwargs)
        try:
            future = super().submit(fn, *args, **kwargs)
        except BaseException:
            lock.release()
            raise
        # Runs in the worker thread when `fn` returns, or at a cancel before it starts.
        future.add_done_callback(lambda _: lock.release())
        return future


_TRACKED_LOOPS: weakref.WeakSet[asyncio.AbstractEventLoop] = weakref.WeakSet()


def track_attempt_threads(loop: asyncio.AbstractEventLoop) -> None:
    """Give `loop` the default executor under which attempt threads hold the run
    lock; the worker calls this at start, before any thread exists."""
    if loop in _TRACKED_LOOPS:
        return
    loop.set_default_executor(_AttemptThreads(thread_name_prefix="asyncio"))
    _TRACKED_LOOPS.add(loop)


@asynccontextmanager
async def _exclusive_attempt(lock_path: Path) -> AsyncIterator[None]:
    """Hold the run lock at `lock_path` until this attempt and every thread it
    started have finished, so at most one attempt's work per run runs at once."""
    track_attempt_threads(asyncio.get_running_loop())
    lock = _RunLock(lock_path, await _wait_for_run_lock(lock_path))
    token = _ATTEMPT_LOCK.set(lock)
    try:
        yield
    finally:
        _ATTEMPT_LOCK.reset(token)
        lock.release()


async def _wait_for_run_lock(lock_path: Path) -> int:
    """The run lock's locked descriptor, polled for while an earlier attempt's work
    still holds it; the activity heartbeats meanwhile. Fails after the bound."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = monotonic() + _ATTEMPT_LOCK_WAIT.total_seconds()
    waiting = False
    while (descriptor := _try_run_lock(lock_path, create=True)) is None:
        if monotonic() >= deadline:
            minutes = round(_ATTEMPT_LOCK_WAIT.total_seconds() / 60)
            raise ApplicationError(
                f"an earlier attempt of this run still held {lock_path.name} "
                f"after {minutes} min",
                type=_ATTEMPT_LOCK_TIMEOUT,
                non_retryable=True,
            )
        if not waiting:
            _log.info("waiting for an earlier attempt to release %s", lock_path.name)
            waiting = True
        await asyncio.sleep(_ATTEMPT_LOCK_POLL.total_seconds())
    return descriptor


def _try_run_lock(lock_path: Path, *, create: bool) -> int | None:
    """`lock_path` opened and locked, or None while another attempt holds it.
    Without `create`, a name that went or was renewed meanwhile counts as held."""
    flags = os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW | (os.O_CREAT if create else 0)
    while True:
        descriptor = os.open(lock_path, flags, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held = os.fstat(descriptor)
            named = os.stat(lock_path, follow_symlinks=False)
        except BlockingIOError:
            os.close(descriptor)
            return None
        except FileNotFoundError:
            os.close(descriptor)  # its holder unlinked it on release
            if not create:
                return None
            continue
        except BaseException:
            os.close(descriptor)
            raise
        if (held.st_dev, held.st_ino) == (named.st_dev, named.st_ino):
            return descriptor
        os.close(descriptor)  # released, and another attempt made a new one
        if not create:
            return None


def _heartbeating[**P, R](work: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    """Heartbeat while the activity runs so a lost attempt is retried in minutes."""

    async def beat() -> None:
        """Heartbeat every interval until cancelled."""
        while True:
            activity.heartbeat()
            await asyncio.sleep(_HEARTBEAT_INTERVAL.total_seconds())

    async def watch(cancelled: threading.Event) -> None:
        """Raise the flag as soon as a cancel is requested: work that waits out its
        thread on a cancel, as the importer does, holds the cancel back from here."""
        await activity.wait_for_cancelled()
        cancelled.set()

    @functools.wraps(work)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        """Run the activity beside its heartbeat and cancel-watch tasks."""
        if not activity.in_activity():
            return await work(*args, **kwargs)
        cancelled = threading.Event()
        _ATTEMPT_CANCELLED.set(cancelled)
        helpers = (asyncio.create_task(beat()), asyncio.create_task(watch(cancelled)))
        try:
            return await work(*args, **kwargs)
        except asyncio.CancelledError:
            cancelled.set()  # thread work cannot be interrupted, so it checks this
            raise
        finally:
            # A cancel landing while these wait is dropped: the work has returned,
            # so its result is the attempt's outcome.
            for helper in helpers:
                helper.cancel()
                with suppress(asyncio.CancelledError):
                    await helper

    return wrapper


@contextmanager
def _attempt_dir(final_root: Path, kind: str) -> Iterator[Path]:
    """A work dir no other attempt shares, locked until its attempt ends."""
    root = final_root.with_name(f".{final_root.name}.{kind}-{uuid4().hex[:12]}")
    root.parent.mkdir(parents=True, exist_ok=True)
    root.mkdir()
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        # The kernel drops the lock with this process, which is what a sweep reads;
        # a sweep that took the new dir before this lock makes one of these raise.
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        root.stat()
        try:
            yield root
        finally:
            if not root.is_symlink() and root.is_dir():
                shutil.rmtree(root)
    finally:
        os.close(descriptor)


def _sweep_abandoned_attempts(envelopes: Path) -> None:
    """Remove work dirs and run locks no running attempt holds; an older release's
    work dirs after 25 h. A run lock is left behind only by a killed worker."""
    for entry in envelopes.iterdir():
        named = _WORK_DIR.fullmatch(entry.name)
        try:
            if named is not None:
                _reclaim(entry, legacy=named["attempt"] is None)
            elif _RUN_LOCK.fullmatch(entry.name):
                _reclaim_run_lock(entry)
        except FileNotFoundError:
            continue  # an overlapping sweep took it first
        except OSError as error:
            # A symlink (ENOTDIR or ELOOP) or an unreadable entry is skipped: this
            # is housekeeping and must not fail the curation it runs in.
            _log.warning("sweep skipped %s: %s", entry, error)


def _reclaim(work_dir: Path, *, legacy: bool) -> None:
    """Remove `work_dir` unless an attempt holds its lock or, legacy, it is recent."""
    descriptor = os.open(work_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return  # its attempt is still running, in this process or another
        idle = _now() - os.fstat(descriptor).st_mtime
        if not legacy or idle > _LEGACY_WORK_DIR_AGE.total_seconds():
            # By name: a dir its owner installed before unlocking has left it.
            shutil.rmtree(work_dir, ignore_errors=True)
    finally:
        os.close(descriptor)


def _reclaim_run_lock(lock_path: Path) -> None:
    """Remove a run lock no attempt holds, as its holder would have on release."""
    descriptor = _try_run_lock(lock_path, create=False)
    if descriptor is None:
        return
    try:
        os.unlink(lock_path)
    finally:
        os.close(descriptor)


def _install_envelope(attempt_root: Path, final_root: Path) -> None:
    """Rename into place; a finished envelope of the same manifest wins."""
    if not (final_root.exists() or final_root.is_symlink()):
        try:
            os.rename(attempt_root, final_root)
            return
        except OSError:
            if not final_root.exists():
                raise
    finished = final_root / MANIFEST_NAME
    if (
        final_root.is_symlink()
        or not finished.is_file()
        or finished.read_bytes() != (attempt_root / MANIFEST_NAME).read_bytes()
    ):
        raise CurationRefused("incomplete_envelope_requires_operator", final_root.name)
