"""Normalize Antigravity's cumulative session counters to plugin usage."""

from typing import Any


def agy_usage(raw: dict[str, Any]) -> dict[str, int]:
    """Include cached tokens in input counts, as the shared usage columns require."""
    values = {
        key: value
        for key, value in raw.items()
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0
    }
    if not values:
        return {}
    cached = values.get("cache_read_tokens", 0)
    return {
        "input_tokens": values.get("input_tokens", 0) + cached,
        "output_tokens": values.get("output_tokens", 0),
        "cached_input_tokens": cached,
    }
