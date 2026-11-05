"""Heartbeat, work-dir and liveness-marker mechanics for dataset curation attempts."""

from __future__ import annotations

import asyncio
import functools
import os
import re
import shutil
import threading
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from contextvars import ContextVar
from datetime import timedelta
from pathlib import Path
from time import time as _now
from uuid import uuid4

from temporalio import activity
from temporalio.exceptions import ApplicationError

from ge_api.services.harbor_dataset_curate import CurationRefused

#: Well inside the workflow's heartbeat timeout, so a live attempt never lapses.
_HEARTBEAT_INTERVAL = timedelta(seconds=30)


class _CancelFlag(threading.Event):
    """A cancel flag set on the loop at once; `install_guard` makes installs atomic."""

    def __init__(self) -> None:
        """Start unset, with the lock an install holds across its check and rename."""
        super().__init__()
        self.install_guard = threading.Lock()


#: Marker refreshes get their own two threads: curation load cannot starve them and a
#: stalled filesystem can strand at most these two.
_MARKER_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="curating-marker")

#: Set when the activity is cancelled, so its thread work stops at a safe point.
_ATTEMPT_CANCELLED: ContextVar[_CancelFlag | None] = ContextVar(
    "attempt_cancelled", default=None
)

#: Past the 24-hour activity deadline no attempt can still be running.
_STALE_ATTEMPT_AGE = timedelta(hours=25)
#: An attempt whose liveness marker is this stale has missed two heartbeat timeouts.
_STALE_MARKER_AGE = timedelta(minutes=10)
#: Liveness markers of the running attempt's work dirs, touched on every heartbeat.
_ATTEMPT_MARKERS: ContextVar[list[Path] | None] = ContextVar(
    "attempt_markers", default=None
)


def _heartbeating[**P, R](work: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    """Heartbeat while the activity runs so a lost attempt is retried in minutes."""

    async def beat(markers: list[Path], work_task: asyncio.Task, stale: list[Path]):
        """Heartbeat and refresh the markers; stop the work once one cannot be."""
        interval = _HEARTBEAT_INTERVAL.total_seconds()
        refreshed: dict[Path, float] = {}
        pending: dict[Path, asyncio.Future] = {}
        while True:
            activity.heartbeat()
            now = _now()
            loop = asyncio.get_running_loop()
            for marker in markers:
                refreshed.setdefault(marker, now)
                # On the marker pool, never the loop: a stalled filesystem must not
                # freeze every activity's heartbeat. One wait covers all markers.
                if marker not in pending:
                    pending[marker] = loop.run_in_executor(
                        _MARKER_POOL, os.utime, marker
                    )
            if pending:
                await asyncio.wait(set(pending.values()), timeout=interval)
            for marker in markers:
                future = pending.get(marker)
                error: BaseException | None = TimeoutError("marker refresh stalled")
                if future is not None and future.done():
                    error = pending.pop(marker).exception()
                if error is None:
                    refreshed[marker] = now
                elif isinstance(error, FileNotFoundError):
                    refreshed.pop(marker, None)  # its attempt already finished
                elif now - refreshed[marker] > _STALE_MARKER_AGE.total_seconds() / 2:
                    stale.append(marker)
            if stale:
                # Past half the window a sweep may remove a dir that is still in use.
                work_task.cancel()
                return
            await asyncio.sleep(interval)

    @functools.wraps(work)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        """Run the activity beside its heartbeat task."""
        if not activity.in_activity():
            return await work(*args, **kwargs)
        cancelled = _CancelFlag()
        markers: list[Path] = []
        stale: list[Path] = []
        _ATTEMPT_CANCELLED.set(cancelled)
        _ATTEMPT_MARKERS.set(markers)
        current = asyncio.current_task()
        assert current is not None
        beating = asyncio.create_task(beat(markers, current, stale))
        try:
            return await work(*args, **kwargs)
        except asyncio.CancelledError:
            cancelled.set()  # at once: the install checks it under its own lock
            if stale:
                raise ApplicationError(
                    f"liveness marker {stale[0].name} could not be refreshed",
                    type="curating_marker_stale",
                ) from None
            raise
        finally:
            beating.cancel()
            with suppress(asyncio.CancelledError):
                await beating

    return wrapper


def _marker(attempt_root: Path) -> Path:
    """The file whose mtime says the attempt owning `attempt_root` is alive."""
    return attempt_root.with_name(f"{attempt_root.name}.alive")


def _attempt_root(final_root: Path, kind: str) -> Path:
    """A work dir no other attempt shares, with a marker the heartbeat keeps fresh."""
    root = final_root.with_name(
        f".{final_root.name}.{kind}-{int(_now())}-{uuid4().hex[:8]}"
    )
    marker = _marker(root)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    registered = _ATTEMPT_MARKERS.get()
    if registered is not None:
        registered.append(marker)
    return root


def _drop_attempt(attempt_root: Path) -> None:
    """Remove an attempt's own work dir and marker."""
    if (
        not attempt_root.is_symlink()
        and attempt_root.exists()
        and attempt_root.is_dir()
    ):
        shutil.rmtree(attempt_root)
    _marker(attempt_root).unlink(missing_ok=True)


def _sweep_stale_attempts(parent: Path, pattern: str) -> None:
    """Remove work dirs whose marker is 10 min stale; unmarked ones go after 25 h."""
    for marker in parent.glob(f"{pattern}.alive"):
        work_dir = marker.with_name(marker.name.removesuffix(".alive"))
        with suppress(FileNotFoundError):
            if (
                not work_dir.exists()
                and _now() - marker.stat().st_mtime > _STALE_MARKER_AGE.total_seconds()
            ):
                marker.unlink()
    for stale in parent.glob(pattern):
        if stale.name.endswith(".alive") or stale.is_symlink() or not stale.is_dir():
            continue
        try:
            idle = _now() - _marker(stale).stat().st_mtime
            limit = _STALE_MARKER_AGE
        except FileNotFoundError:
            named = re.search(r"-(\d{10})-[0-9a-f]{8}$", stale.name)
            # An older release's unsuffixed dir has no start stamp in its name.
            try:
                idle = _now() - (int(named[1]) if named else stale.stat().st_mtime)
            except FileNotFoundError:
                continue  # an overlapping sweep took it first
            limit = _STALE_ATTEMPT_AGE
        if idle > limit.total_seconds():
            shutil.rmtree(stale, ignore_errors=True)
            _marker(stale).unlink(missing_ok=True)


def _sweep_finished_run(final_root: Path) -> None:
    """Reclaim this run's lost attempts once its envelope is finished."""
    for kind in ("revalidating", "curating"):
        _sweep_stale_attempts(final_root.parent, f".{final_root.name}.{kind}-*")


def _install_envelope(attempt_root: Path, final_root: Path) -> None:
    """Rename into place; a finished envelope of the same manifest wins."""
    if not (final_root.exists() or final_root.is_symlink()):
        try:
            os.rename(attempt_root, final_root)
            return
        except OSError:
            if not final_root.exists():
                raise
    manifest = "harbor-dataset-manifest.v1.json"
    finished = final_root / manifest
    if (
        final_root.is_symlink()
        or not finished.is_file()
        or finished.read_bytes() != (attempt_root / manifest).read_bytes()
    ):
        raise CurationRefused("incomplete_envelope_requires_operator", final_root.name)
