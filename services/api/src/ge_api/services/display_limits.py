"""Allocation-bounded size checks for derived display projections."""

import json
from typing import Any

from ge_core.storage_stream import TooLarge


def bounded_json_size(value: Any, limit: int) -> int:
    """Count JSON bytes in small string windows before allocating full serialization."""
    total = 0

    def add(size: int) -> None:
        """Refuse the first window that exceeds the remaining playback budget."""
        nonlocal total
        total += size
        if total > limit:
            raise TooLarge("display_limit")

    def visit(item: Any) -> None:
        """Count containers recursively without copying their strings or members."""
        if isinstance(item, str):
            add(2)
            for offset in range(0, len(item), 8192):
                encoded = json.dumps(item[offset : offset + 8192], ensure_ascii=False)
                add(len(encoded.encode("utf-8")) - 2)
        elif isinstance(item, dict):
            add(2 + max(0, len(item) - 1))
            for key, child in item.items():
                visit(key if isinstance(key, str) else json.dumps(key))
                add(1)
                visit(child)
        elif isinstance(item, (list, tuple)):
            add(2 + max(0, len(item) - 1))
            for child in item:
                visit(child)
        else:
            add(len(json.dumps(item).encode("utf-8")))

    visit(value)
    return total
