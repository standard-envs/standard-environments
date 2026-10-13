"""Shared limits for comparison admission and retained worker inputs."""

import asyncio
import json
from typing import Any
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


def encode_comparison_snapshot(
    baseline_analysis_id: str,
    sources: list[dict[str, Any]],
    *,
    max_bytes: int = MAX_COMPARISON_INPUT_BYTES,
) -> bytes:
    """Bound serialized UTF-8 JSON, including escaped content and metadata."""
    body = bytearray()
    for chunk in json.JSONEncoder().iterencode(
        {"schema": 1, "baseline_analysis_id": baseline_analysis_id, "sources": sources}
    ):
        encoded = chunk.encode("utf-8")
        if len(body) + len(encoded) > max_bytes:
            raise ValueError("comparison inputs exceed 32 MiB; select fewer reports")
        body.extend(encoded)
    return bytes(body)
