"""Claude token counters projected onto the shared plugin usage fields."""

from typing import Any


def claude_usage(usage: dict[str, Any]) -> dict[str, int]:
    """Include cache reads and writes in prompt totals without counting them twice."""
    counts = {
        key: value
        for key, value in usage.items()
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0
    }
    for native, shared in (
        ("cache_read_input_tokens", "cached_input_tokens"),
        ("cache_creation_input_tokens", "cache_write_input_tokens"),
    ):
        if native in counts:
            value = counts.pop(native)
            counts[shared] = value
            counts["input_tokens"] = counts.get("input_tokens", 0) + value
    return counts
