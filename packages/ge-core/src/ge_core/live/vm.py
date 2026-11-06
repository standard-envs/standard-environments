"""Publish Harbor's native filesystem changes; the worker seals after materialising."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import sys
import threading
from collections.abc import Callable, Iterable
from pathlib import Path
from uuid import UUID

from watchfiles._rust_notify import RustNotify

from ge_core.gcp_batch.objects import NamedObjectStore
from ge_core.live.watcher import TrialWatcher
from ge_core.live_relay import LiveRelayPush

logger = logging.getLogger(__name__)

Scrub = Callable[[str], str]
_EVENT_BATCH_SECONDS = 1.0


class _NativeTreeChanges:
    """Require watchfiles' native recursive backend for a phase's output tree."""

    def __init__(
        self, paths: Iterable[Path], *, predicate: Callable[[Path], bool] | None = None
    ) -> None:
        """Subscribe before the first phase snapshot, including absent output roots."""
        if sys.platform not in {"linux", "darwin"}:
            raise RuntimeError("Native live publication requires Linux or macOS")
        self.paths = tuple(path.absolute() for path in paths)
        self.predicate = predicate
        self._stop = threading.Event()
        self._subscribe()

    def _roots(self) -> dict[Path, tuple[int, int]]:
        """Retain parent inode identities so atomic replacement renews subscriptions."""
        roots = {}
        for target in self.paths:
            root = target.parent
            while True:
                try:
                    info = root.stat()
                    break
                except OSError:
                    if root == root.parent:
                        raise
                    root = root.parent
            roots[root] = (info.st_dev, info.st_ino)
        return roots

    def _subscribe(self) -> None:
        """Reject and close watchfiles 1.2.0's errno-38 polling fallback immediately."""
        for attempt in range(3):
            roots = self._roots()
            try:
                notify = RustNotify(
                    [os.fspath(path) for path in roots], False, False, 300, True, False
                )
                break
            except (OSError, RuntimeError):
                if attempt == 2 or self._roots() == roots:
                    raise
        # v1.2.0 src/lib.rs:205-225 can fall back despite force_polling=False;
        # its __repr__ at 330-332 exposes the selected backend.
        if not repr(notify).startswith("RustNotify(Recommended("):
            notify.close()
            raise RuntimeError("Native recursive filesystem notifications unavailable")
        old = getattr(self, "_notify", None)
        self._notify, self._identities = notify, roots
        if old is not None:
            old.close()

    def wait(self, timeout: float | None = None) -> set[Path]:
        """Wait for native changes, excluding the publisher's generated previews."""
        events = self._notify.watch(
            25,
            10,
            0 if timeout is None else max(1, math.ceil(timeout * 1000)),
            self._stop,
        )
        if isinstance(events, str):
            return set()
        if self._roots() != self._identities:
            self._subscribe()
        return {
            Path(path)
            for _, path in events
            if ".ge-live" not in Path(path).parts
            and (self.predicate is None or self.predicate(Path(path)))
            and any(
                Path(path) == target
                or Path(path) in target.parents
                or target in Path(path).parents
                for target in self.paths
            )
        }

    def wake(self) -> None:
        """Stop the native queue wait when publication finishes."""
        self._stop.set()

    def close(self) -> None:
        """Release watchfiles' native recursive subscription."""
        self._notify.close()


class _AsyncTreeChanges:
    """Deliver native recursive changes into the phase's asyncio wake event."""

    def __init__(
        self, paths: Iterable[Path], *, predicate: Callable[[Path], bool] | None = None
    ) -> None:
        """Install watches before starting the event delivery thread."""
        self.native = (
            _NativeTreeChanges(paths)
            if predicate is None
            else _NativeTreeChanges(paths, predicate=predicate)
        )
        self.changed = asyncio.Event()
        self.error: BaseException | None = None
        self._loop = asyncio.get_running_loop()
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._watch, daemon=True)
        self._thread.start()

    def _watch(self) -> None:
        """Wait for native events and surface backend failures to publication."""
        try:
            while not self._stopped.is_set():
                if self.native.wait():
                    self._loop.call_soon_threadsafe(self.changed.set)
        except BaseException as exc:
            self.error = exc
            self._loop.call_soon_threadsafe(self.changed.set)

    def check(self) -> None:
        """Surface native failures without a polling fallback."""
        if self.error is not None:
            raise RuntimeError("Native filesystem watcher failed") from self.error

    async def close(self) -> None:
        """Join the native waiter before releasing its subscription."""
        self._stopped.set()
        self.native.wake()
        await asyncio.to_thread(self._thread.join)
        self.native.close()


class VmLivePublication:
    """Fold and relay changed phase output without scanning idle directories."""

    def __init__(
        self,
        store: NamedObjectStore,
        *,
        job_id: UUID,
        phase: str,
        output_dir: Path,
        harbor_log: Path,
        scrub: Scrub,
        poll_seconds: float,
    ) -> None:
        """Retain the legacy interval argument as failure retry backoff only."""
        self._job_id = job_id
        self._output_dir = output_dir
        self._harbor_log = harbor_log
        self._scrub = scrub
        self._retry_seconds = poll_seconds
        self._watcher = TrialWatcher()
        self._push = LiveRelayPush(store, job_id=job_id, phase=phase)

    async def tick(self) -> int:
        """Tail, fold, publish locally, then push the delta; objects written."""
        worker = asyncio.create_task(
            asyncio.to_thread(
                self._watcher.watch_job,
                self._output_dir,
                job_id=self._job_id,
                scrub=self._scrub,
                drain=True,
                raise_on_error=True,
            )
        )
        try:
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                await worker
                raise
        finally:
            written = await self._push.sync(
                self._output_dir, harbor_log=self._harbor_log, scrub=self._scrub
            )
        return written

    async def run(self, stop: asyncio.Event) -> None:
        """Publish at startup and on native changes, retrying only failed attempts."""
        try:
            changes = _AsyncTreeChanges([self._output_dir, self._harbor_log])
        except Exception:  # noqa: BLE001 -- the final snapshot still owns completion
            logger.warning("native live publication unavailable", exc_info=True)
            return
        stopped = asyncio.create_task(stop.wait())
        try:
            while not stop.is_set():
                changes.changed.clear()
                changes.check()
                failed = False
                try:
                    await self.tick()
                except Exception:  # noqa: BLE001 -- telemetry cannot sink a phase
                    logger.warning("live publication tick failed safely", exc_info=True)
                    failed = True
                if stop.is_set():
                    break
                changed = asyncio.create_task(changes.changed.wait())
                try:
                    # Only failed publication arms a retry backoff.
                    # Successful snapshots wait indefinitely for native changes or Stop.
                    done, _ = await asyncio.wait(
                        [changed, stopped],
                        timeout=self._retry_seconds if failed else None,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if changed in done and not stopped.done():
                        await asyncio.wait([stopped], timeout=_EVENT_BATCH_SECONDS)
                finally:
                    changed.cancel()
                    await asyncio.gather(changed, return_exceptions=True)
        except Exception:  # noqa: BLE001 -- the final snapshot still owns completion
            logger.warning("native live publication unavailable", exc_info=True)
        finally:
            stopped.cancel()
            await asyncio.gather(stopped, return_exceptions=True)
            try:
                await changes.close()
            except Exception:  # noqa: BLE001 -- native telemetry cleanup cannot sink a phase
                logger.warning(
                    "native live publication cleanup failed safely", exc_info=True
                )

    async def finish(self) -> None:
        """Harbor has exited: publish and push whatever it wrote last."""
        try:
            await self.tick()
        except Exception:  # noqa: BLE001 -- telemetry cannot sink a phase
            logger.warning("final live publication failed safely", exc_info=True)
        finally:
            self._watcher.retire_job(self._output_dir)
