"""The API applies its log setup: a live-read line prints under the WARNING root."""

from __future__ import annotations

import logging

import ge_api.main  # noqa: F401 -- importing it applies the API's log setup
from ge_api.services import stored_leaderboard


def test_a_live_read_line_prints() -> None:
    """The line STA-363 counts viewer reads from, with the root as production has it."""
    root, lines = logging.getLogger(), []
    handler = logging.Handler()
    handler.emit = lambda record: lines.append(record.getMessage())
    level = root.level
    root.setLevel(logging.WARNING)
    root.addHandler(handler)
    try:
        stored_leaderboard.reads_live(("benchmark", "b1"), "viewer")
    finally:
        root.removeHandler(handler)
        root.setLevel(level)

    assert lines == ["leaderboard_live_read kind=benchmark owner=b1 reason=viewer"]
