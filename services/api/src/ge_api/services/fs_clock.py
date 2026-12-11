"""Filesystem-timestamp clock helpers shared by stat-cached digest checks."""

from __future__ import annotations

import math
import sys
import time

# Linux UAPI <linux/time.h>: VFS current_time() stamps inodes from this clock.
_LINUX_CLOCK_REALTIME_COARSE = 5


def _fs_clock_id() -> int:
    """Clock id matching kernel inode timestamps on this platform."""
    if sys.platform == "linux":
        return int(getattr(time, "CLOCK_REALTIME_COARSE", _LINUX_CLOCK_REALTIME_COARSE))
    return time.CLOCK_REALTIME


def fs_clock_now_ns() -> int:
    """Current filesystem-timestamp clock reading in nanoseconds."""
    try:
        return time.clock_gettime_ns(_fs_clock_id())
    except (AttributeError, OSError):
        return time.time_ns()


def fs_clock_resolution_ns() -> int:
    """OS-reported resolution of the filesystem-timestamp clock in nanoseconds."""
    try:
        seconds = time.clock_getres(_fs_clock_id())
    except (AttributeError, OSError):
        try:
            seconds = time.clock_getres(time.CLOCK_REALTIME)
        except (AttributeError, OSError):
            return 1
    return max(1, math.ceil(seconds * 1_000_000_000))


__all__ = [
    "fs_clock_now_ns",
    "fs_clock_resolution_ns",
]
