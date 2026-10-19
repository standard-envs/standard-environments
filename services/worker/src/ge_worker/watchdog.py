"""Exit the worker when its event loop stops running, so compose restarts it."""

from __future__ import annotations

import asyncio
import faulthandler
import logging
import os
import sys
import threading
import time
from collections.abc import Callable
from typing import TextIO

logger = logging.getLogger("ge_worker.watchdog")

#: Exit status of a stalled worker, distinct from `WorkerFailFast`'s 1.
STALLED_EXIT_CODE = 70


class LoopWatchdog:
    """A loop task stamps the time; a thread exits the process once the stamp ages."""

    def __init__(
        self,
        limit_seconds: float,
        *,
        exit: Callable[[int], object] = os._exit,
        stream: TextIO = sys.stderr,
    ) -> None:
        """Exit after `limit_seconds` of loop silence; `exit` and `stream` are seams."""
        self._limit = limit_seconds
        self._interval = limit_seconds / 10
        self._exit = exit
        self._stream = stream
        self._stamp = time.monotonic()
        self._stopped = threading.Event()
        self._beat: asyncio.Task[None] | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Begin stamping on the running loop and watching from a daemon thread."""
        self._stamp = time.monotonic()
        self._beat = asyncio.get_running_loop().create_task(self._stamp_forever())
        self._thread = threading.Thread(
            target=self._watch, name="ge-loop-watchdog", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        """Stop watching; a later stall goes unnoticed."""
        self._stopped.set()
        if self._beat is not None:
            self._beat.cancel()
        if self._thread is not None:
            self._thread.join()

    async def _stamp_forever(self) -> None:
        """Record that the loop ran, every tenth of the limit."""
        while True:
            self._stamp = time.monotonic()
            await asyncio.sleep(self._interval)

    def _watch(self) -> None:
        """Exit once the loop has been silent past the limit."""
        while not self._stopped.wait(self._interval):
            silent = time.monotonic() - self._stamp
            if silent <= self._limit:
                continue
            # Exit even if the stalled loop holds the logging lock or stderr is full.
            fallback = threading.Timer(self._interval, self._exit, (STALLED_EXIT_CODE,))
            fallback.daemon = True
            fallback.start()
            faulthandler.dump_traceback(file=self._stream, all_threads=True)
            self._stream.flush()
            logger.critical(
                "worker stalled: event loop silent for %.0fs; exiting for restart",
                silent,
            )
            self._exit(STALLED_EXIT_CODE)
            fallback.cancel()
            return
