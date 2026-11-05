"""Heartbeat, cancel flag and work-dir locking for dataset curation attempts."""

from __future__ import annotations

import asyncio
import fcntl
import functools
import logging
import os
import re
import shutil
import threading
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from datetime import timedelta
from pathlib import Path
from time import time as _now
from uuid import uuid4

from temporalio import activity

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


def _heartbeating[**P, R](work: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    """Heartbeat while the activity runs so a lost attempt is retried in minutes."""

    async def beat() -> None:
        """Heartbeat every interval until cancelled."""
        while True:
            activity.heartbeat()
            await asyncio.sleep(_HEARTBEAT_INTERVAL.total_seconds())

    @functools.wraps(work)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        """Run the activity beside its heartbeat task."""
        if not activity.in_activity():
            return await work(*args, **kwargs)
        cancelled = threading.Event()
        _ATTEMPT_CANCELLED.set(cancelled)
        beating = asyncio.create_task(beat())
        try:
            return await work(*args, **kwargs)
        except asyncio.CancelledError:
            cancelled.set()  # thread work cannot be interrupted, so it checks this
            raise
        finally:
            beating.cancel()
            # A cancel landing while this waits is dropped: the work has returned,
            # so its result is the attempt's outcome.
            with suppress(asyncio.CancelledError):
                await beating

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
    """Remove work dirs no running attempt holds; an older release's after 25 h."""
    for work_dir in envelopes.iterdir():
        named = _WORK_DIR.fullmatch(work_dir.name)
        if named is None:
            continue
        try:
            _reclaim(work_dir, legacy=named["attempt"] is None)
        except FileNotFoundError:
            continue  # an overlapping sweep took it first
        except OSError as error:
            # A symlink (ENOTDIR or ELOOP) or an unreadable dir is skipped: this is
            # housekeeping and must not fail the curation it runs in.
            _log.warning("sweep skipped %s: %s", work_dir, error)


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
