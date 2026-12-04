"""The API's production log setup: our INFO lines print under its WARNING root."""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest

import ge_api.main  # noqa: F401 -- importing it applies the API's log setup
from ge_api.services import stored_leaderboard


@pytest.fixture
def printed() -> Iterator[list[str]]:
    """What reaches the root's handlers with the root at WARNING, as production runs."""
    root, lines = logging.getLogger(), []
    handler = logging.Handler()
    handler.emit = lambda record: lines.append(record.getMessage())
    level = root.level
    root.setLevel(logging.WARNING)
    root.addHandler(handler)
    yield lines
    root.removeHandler(handler)
    root.setLevel(level)


def test_a_live_read_line_prints(printed: list[str]) -> None:
    """The line STA-363 counts viewer reads from."""
    stored_leaderboard.reads_live(("benchmark", "b1"), "viewer")

    assert printed == ["leaderboard_live_read kind=benchmark owner=b1 reason=viewer"]


@pytest.mark.parametrize(
    "name",
    [
        "ge_api.services.stored_leaderboard",
        "ge_api.services.stored_dataset_rounds",
        "ge_core.adapters.gcp_batch_runner",
    ],
)
def test_our_packages_info_lines_print(printed: list[str], name: str) -> None:
    """Every plain logger in either package, not only the ones that were noticed."""
    logging.getLogger(name).info("probe")

    assert printed == ["probe"]


def test_a_library_info_line_stays_quiet(printed: list[str]) -> None:
    """The root keeps WARNING, so a dependency's INFO chatter still does not print."""
    logging.getLogger("httpx").info("probe")

    assert printed == []
