"""The live-read lines print under the API's WARNING root; other INFO does not."""

from __future__ import annotations

import logging
from types import ModuleType

import pytest

# This suite shares its root-level helpers by importing sibling test modules.
from drain_timing_support import PROCESS_ROOT_LEVELS
from test_launch_stage_lines import _root_at

from ge_api.services import stored_dataset_rounds, stored_leaderboard


def test_a_live_read_line_prints_and_other_api_info_does_not(caplog) -> None:
    """The line STA-363 counts viewer reads from, under the root the API runs with."""
    with _root_at(PROCESS_ROOT_LEVELS["api"]):
        stored_leaderboard.reads_live(("benchmark", "b1"), "viewer")
        logging.getLogger("ge_api.services.jobs").info("queued job")

    assert caplog.messages == [
        "leaderboard_live_read kind=benchmark owner=b1 reason=viewer"
    ]


@pytest.mark.parametrize("module", [stored_leaderboard, stored_dataset_rounds])
def test_a_building_lines_logger_is_on_under_the_api_root(module: ModuleType) -> None:
    """Both modules write `leaderboard_building` to their own logger."""
    with _root_at(PROCESS_ROOT_LEVELS["api"]):
        assert module.logger.isEnabledFor(logging.INFO)
