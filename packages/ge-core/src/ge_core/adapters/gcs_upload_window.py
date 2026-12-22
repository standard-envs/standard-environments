"""Per-adapter upload admission and transport feedback for GCS."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class UploadStats:
    """Aggregate physical uploads, excluding duplicate callers and read traffic."""

    limit: int
    in_flight: int
    retries: int
    transient_errors: int
    last_error: str | None
    bytes_per_second: float


class UploadWindow:
    """Admit new writes at the current limit while existing writers drain."""

    def __init__(self, ceiling: int) -> None:
        """Start at the operator's configured ceiling."""
        self._ceiling = self._limit = ceiling
        self._in_flight = self._errors = self._retries = self._bytes = 0
        self._healthy = 0
        self._last_error: str | None = None
        self._first_failure: float | None = None
        self._last_change = 0.0
        self._clock = time.monotonic
        self._started: float | None = None
        self._changed = asyncio.Condition()
        self._writing = ContextVar("gcs_writing", default=False)

    @property
    def stats(self) -> UploadStats:
        """Expose effective capacity and confirmed new payload bytes per second."""
        elapsed = self._clock() - self._started if self._started is not None else 0
        return UploadStats(
            self._limit,
            self._in_flight,
            self._retries,
            self._errors,
            self._last_error,
            self._bytes / elapsed if elapsed > 0 else 0.0,
        )

    @property
    def writing(self) -> bool:
        """Exclude unrelated reads and bucket operations from feedback."""
        return self._writing.get()

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        """Wait for capacity after deduplication and return it on every exit."""
        async with self._changed:
            await self._changed.wait_for(lambda: self._in_flight < self._limit)
            self._in_flight += 1
            if self._started is None:
                self._started = self._clock()
        token = self._writing.set(True)
        try:
            yield
        finally:
            self._writing.reset(token)
            async with self._changed:
                self._in_flight -= 1
                self._changed.notify(max(0, self._limit - self._in_flight))

    def _resize(self, limit: int, now: float) -> None:
        """Apply each change to subsequent admissions and report it once."""
        self._healthy = 0
        self._last_change = now
        if limit != self._limit:
            self._limit = limit
            logger.info(
                "GCS upload capacity changed ceiling=%d stats=%s",
                self._ceiling,
                self.stats,
            )

    def failure(self, error: BaseException, *, retrying: bool) -> None:
        """Halve on two transport failures close together, even during SDK retries."""
        now = self._clock()
        self._last_error = type(error).__name__
        self._errors += 1
        self._retries += int(retrying)
        self._healthy = 0
        self._last_change = now
        # TestPrism, 2026-12-21: concurrent route errors tripped the uplink.
        if self._first_failure is None or now - self._first_failure > 10:
            self._first_failure = now
        else:
            self._first_failure = None
            self._resize(max(1, self._limit // 2), now)

    def success(self, created_bytes: int) -> None:
        """Recover one slot after eight clean writes and at least a second."""
        self._bytes += created_bytes
        self._healthy += 1
        if self._healthy >= 8:
            self._first_failure = None
            now = self._clock()
            if self._limit < self._ceiling and now - self._last_change >= 1:
                self._resize(self._limit + 1, now)
