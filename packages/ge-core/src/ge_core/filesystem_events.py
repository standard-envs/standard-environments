"""Native filesystem change delivery for local process and live observers."""

from __future__ import annotations

import asyncio
import math
import os
import sys
import threading
from collections.abc import Callable, Iterable
from pathlib import Path

from watchfiles._rust_notify import RustNotify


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
