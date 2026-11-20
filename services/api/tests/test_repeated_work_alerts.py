"""The repeated-work alerts match the lines the control plane really logs."""

from __future__ import annotations

import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ge_api.services.trace_metrics import refresh_stale
from ge_core.process_logging import PROCESS_LOG_FORMAT

ALERTS = Path(__file__).parents[3] / "infra/control-plane/dev/alerting.tf"
MESSAGE_FILTER = "jsonPayload.message=~"
MESSAGE_EXTRACT = "REGEXP_EXTRACT(jsonPayload.message, "


def _block(opening: str) -> str:
    """The Terraform text of the block in `alerting.tf` that starts with *opening*."""
    text = ALERTS.read_text()
    start = text.index(opening)
    return text[start : text.index("\n}\n", start)]


def _pattern(block: str, before: str) -> str:
    """The regex *block* writes after *before*, taken out of its quoted HCL string."""
    found = re.search(re.escape(before) + r'\\"(.*?)\\"', block)
    assert found is not None, before
    return found.group(1)


def _sessions():
    """A session factory for a pass whose listing and saver are stand-ins."""

    @asynccontextmanager
    async def scope():
        """One session that accepts the pass's commit and rollback."""
        yield AsyncMock()

    return scope


async def _pass_lines(caplog, label, states, find_error) -> list[str]:
    """Run one pass named *label* over a trial per state, an exception being a save
    that raises, and return its log lines as production formats them."""
    results = iter(states)

    async def saver(*_args, **_kwargs):
        """Answer the next trial's state, or raise it."""
        result = next(results)
        if isinstance(result, Exception):
            raise result
        return {"state": result}

    find = AsyncMock(return_value=[uuid4() for _ in states], side_effect=find_error)
    with caplog.at_level(logging.INFO, logger="ge_api.services.trace_metrics"):
        await refresh_stale(
            _sessions(),
            label=label,
            find=find,
            saver=saver,
            storage=None,
            lane_output_storage=None,
            concurrency=1,
        )
    formatter = logging.Formatter(PROCESS_LOG_FORMAT)
    return [formatter.format(record) for record in caplog.records]


@pytest.mark.parametrize("label", ["trial records", "trace metrics"])
@pytest.mark.parametrize(
    ("states", "find_error", "counted"),
    [
        (["unavailable"], None, 1),
        (["available", "unavailable", "current"], None, 1),
        ([RuntimeError("commit lost"), "available"], None, 1),
        ([], OSError("database down"), 1),
        (["available", "current", "withheld"], None, 0),
        ([], None, 0),
    ],
    ids=["unsaved", "unsaved-among-saved", "failed", "unlisted", "drained", "empty"],
)
async def test_the_alert_counts_a_pass_that_left_work_undone_once(
    caplog, label, states, find_error, counted
) -> None:
    """An undrained pass is counted once under its own name, a drained one never."""
    metric = _block('resource "google_logging_metric" "undrained_passes"')
    counts = re.compile(_pattern(metric, MESSAGE_FILTER))
    names = re.compile(_pattern(metric, MESSAGE_EXTRACT))

    lines = await _pass_lines(caplog, label, states, find_error)

    matched = [line for line in lines if counts.search(line)]
    assert len(matched) == counted
    assert [names.search(line)[1] for line in matched] == [label] * counted


@pytest.mark.filterwarnings("ignore:Possible nested set:FutureWarning")
def test_the_warning_metric_counts_a_warning_line_under_its_logger() -> None:
    """A WARNING line as production formats it is counted by logger; INFO is not."""
    levels = _pattern(_block("  level_match = {"), MESSAGE_FILTER)
    warning = re.compile(levels.replace("${level}", "WARNING"))
    logger = re.compile(_pattern(_block("  logger_label"), MESSAGE_EXTRACT))
    formatter = logging.Formatter(PROCESS_LOG_FORMAT)

    def line(level: int) -> str:
        """One record of `ge_api.services.job_logs` at *level*, formatted."""
        record = logging.LogRecord(
            "ge_api.services.job_logs",
            level,
            __file__,
            1,
            "no exact scrubber",
            (),
            None,
        )
        return formatter.format(record)

    metric = _block('resource "google_logging_metric" "warning_lines"')
    assert "local.level_match.WARNING" in metric
    assert re.search(r"\blogger\s*=\s*local\.logger_label\b", metric)
    assert warning.search(line(logging.WARNING))
    assert logger.search(line(logging.WARNING))[1] == "ge_api.services.job_logs"
    assert not warning.search(line(logging.INFO))
