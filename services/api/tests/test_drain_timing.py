"""A drain with rows logs one line of its size and the milliseconds of each step, the
only record production has of where a job end's seconds go."""

from __future__ import annotations

import logging
import re

from test_campaign_cells import _campaign, _trial

from ge_core.ports.runner import RunStatus

#: The drain's one line, every field present, for one job's end.
DRAIN_LINE = re.compile(
    r"score drain families=1 jobs=1 statements=[1-9]\d* projection_ms=\d+"
    r" run_lock_ms=\d+ marks_ms=\d+ campaign_ms=\d+ comparisons_ms=\d+ total_ms=\d+"
)


async def test_a_job_end_drain_logs_each_steps_milliseconds(
    client, session, users, fake_catalogs, caplog
) -> None:
    """A campaign job's end logs its family, its job, the statements it sent and the
    milliseconds of the projection, run lock, marks, campaign and comparison steps."""
    _, jobs = await _campaign(client, session, fake_catalogs)
    caplog.set_level(logging.INFO, logger="ge_api.services.score_projection")
    caplog.clear()
    await _trial(session, jobs[0], reward=0.5)
    jobs[0].status = jobs[0].terminal_status = RunStatus.SUCCEEDED
    await session.commit()

    lines = [record.getMessage() for record in caplog.records]
    assert [line for line in lines if DRAIN_LINE.fullmatch(line)], lines
