"""Shared limits for comparison admission and retained worker inputs."""

import asyncio
from weakref import WeakKeyDictionary

MAX_COMPARISON_INPUT_BYTES = 32 * 1024 * 1024
COMPARISON_FILES = ("SUMMARY.md", "metrics.json", "recommendations.json")
COMPARISON_ADMISSION_CONCURRENCY = 2


_ADMISSION_SLOTS: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    WeakKeyDictionary()
)


def comparison_admission_slots() -> asyncio.Semaphore:
    """The two comparison request slots shared by routes in this API event loop."""
    return _ADMISSION_SLOTS.setdefault(
        asyncio.get_running_loop(), asyncio.Semaphore(COMPARISON_ADMISSION_CONCURRENCY)
    )
