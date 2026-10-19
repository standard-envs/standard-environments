"""Bounded native trace iteration and shared credential masking."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from pathlib import Path

from ge_core.scrubber import scrub

#: The longest event line parsed; a longer one (a huge tool output) is skipped unread.
MAX_EVENT_LINE = 4 * 1024 * 1024


def event_lines(events: Path) -> Iterable[str]:
    """The lines of a JSONL stream, each read with a bound; one past `MAX_EVENT_LINE` is
    drained in pieces and skipped, so no line is ever held whole."""
    with events.open(encoding="utf-8", errors="replace") as handle:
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
