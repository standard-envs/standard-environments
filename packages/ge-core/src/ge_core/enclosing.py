"""Find a file or folder near the code: in a checkout, or the control-plane `/app`."""

from __future__ import annotations

from pathlib import Path


def enclosing(relative: Path, *starts: Path) -> Path | None:
    """The first existing `relative` under a start or its parents, in `starts` order;
    `ge_core.config` keeps its own loop: the runner contract hashes its bytes."""
    for start in starts:
        for root in (start, *start.parents):
            candidate = root / relative
            if candidate.exists():
                return candidate
    return None
