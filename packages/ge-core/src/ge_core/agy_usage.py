"""Normalize Antigravity's cumulative session counters to plugin usage."""

AGY_COUNTERS = ("input_tokens", "output_tokens", "cache_read_tokens")


def agy_counters(raw: object) -> dict[str, int]:
    """Keep only known, valid native counters so incomplete results can merge."""
    if not isinstance(raw, dict):
        return {}
    return {
        key: value
        for key, value in raw.items()
        if key in AGY_COUNTERS
        and isinstance(value, int)
        and not isinstance(value, bool)
        and value >= 0
    }


def agy_usage(raw: object) -> dict[str, int]:
    """Include cached tokens in input counts, as the shared usage columns require."""
    values = agy_counters(raw)
    if not values:
        return {}
    cached = values.get("cache_read_tokens", 0)
    return {
        "input_tokens": values.get("input_tokens", 0) + cached,
        "output_tokens": values.get("output_tokens", 0),
        "cached_input_tokens": cached,
    }
