"""Bounded native trace iteration and shared credential masking."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterable, Sequence
from pathlib import Path

from ge_core.scrubber import scrub

#: The longest event line parsed; a longer one (a huge tool output) is skipped unread.
MAX_EVENT_LINE = 4 * 1024 * 1024


def event_lines(events: Path, identity: tuple[int, int] | None = None) -> Iterable[str]:
    """Bound JSONL lines, optionally verifying the regular descriptor's identity.
    Drain and skip lines past `MAX_EVENT_LINE` without holding them whole."""
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
    with (
        events.open(encoding="utf-8", errors="replace")
        if identity is None
        else os.fdopen(os.open(events, flags), encoding="utf-8", errors="replace")
    ) as handle:
        if identity is not None:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != identity:
                raise ValueError("not the file that was checked")
        while line := handle.readline(MAX_EVENT_LINE):
            if line.endswith("\n") or len(line) < MAX_EVENT_LINE:
                yield line
                continue
            rest = handle.readline(MAX_EVENT_LINE)
            if not rest:
                yield line  # exactly the limit, ending the stream without a newline
            while rest and not rest.endswith("\n"):
                rest = handle.readline(MAX_EVENT_LINE)


def mask_text(text: str, material: Sequence[str]) -> str:
    """*text* with credential shapes and each of the run's own values masked."""
    # Review (PR 883): masks catch accidental leaks; an agent can encode credentials
    # past any mask and has egress, so the principal requires traces to remain retained.
    text = scrub(text, material)
    for value in material:
        text = text.replace(value, "[redacted]")
    return text
