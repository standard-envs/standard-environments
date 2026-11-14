"""A drain with rows logs one line of its size and the milliseconds of each step, the
only record production has of where a job end's seconds go."""

from __future__ import annotations

import logging
import re
from types import SimpleNamespace

from test_campaign_cells import _campaign, _trial

from ge_api.services import score_projection
from ge_core.ports.runner import RunStatus

#: The drain's one line, every field present.
DRAIN_LINE = re.compile(
    r"score drain families=(\d+) jobs=(\d+) statements=([1-9]\d*) skip_ms=\d+"
    r" projection_ms=\d+ run_lock_ms=\d+ marks_ms=\d+ campaign_ms=\d+"
    r" comparisons_ms=\d+ total_ms=\d+"
)


async def _end_a_job(session, job, caplog) -> list[str]:
    """Land a trial and end *job* in one commit; returns the drain lines it logged."""
    caplog.set_level(logging.INFO, logger="ge_api.services.score_projection")
    caplog.clear()
    await _trial(session, job, reward=0.5)
    job.status = job.terminal_status = RunStatus.SUCCEEDED
    await session.commit()
    messages = [record.getMessage() for record in caplog.records]
    return [line for line in messages if DRAIN_LINE.fullmatch(line)]


async def test_a_job_end_drain_logs_each_steps_milliseconds(
    client, session, users, fake_catalogs, caplog
) -> None:
    """A campaign job's end logs its family, its job, the statements it sent and the
    milliseconds of the skip, projection, run lock, marks, campaign and comparisons."""
    _, jobs = await _campaign(client, session, fake_catalogs)

    lines = await _end_a_job(session, jobs[0], caplog)

    sizes = [match.groups()[:2] for match in map(DRAIN_LINE.fullmatch, lines) if match]
    assert sizes == [("1", "1")]


async def test_a_failed_projection_counts_and_the_steps_sum_to_the_total(
    client, session, users, fake_catalogs, caplog, monkeypatch
) -> None:
    """A projection attempt that raises still counts in projection_ms, and the steps sum
    to total_ms, on a clock that moves only inside the skip and the projection."""
    _, jobs = await _campaign(client, session, fake_catalogs)
    now = [0.0]
    clock = SimpleNamespace(monotonic=lambda: now[0])
    monkeypatch.setattr(score_projection, "time", clock)
    skip = score_projection.skip_unscored

    async def slow_skip(*args):  # noqa: ANN002, ANN202
        """Skip unscored families as the drain does, taking half a second."""
        now[0] += 0.5
        return await skip(*args)

    async def failing_projection(*_args):  # noqa: ANN002, ANN202
        """Spend a second, then fail as a projection that raises does."""
        now[0] += 1.0
        raise RuntimeError("projection failed")

    monkeypatch.setattr(score_projection, "skip_unscored", slow_skip)
    monkeypatch.setattr(score_projection, "project_changes", failing_projection)

    [line] = await _end_a_job(session, jobs[0], caplog)

    fields = dict(part.split("=") for part in line.split()[2:])
    assert (fields["skip_ms"], fields["projection_ms"]) == ("500", "1000")
    steps = sum(int(fields[f"{step}_ms"]) for step in score_projection.DRAIN_STEPS)
    assert steps == int(fields["total_ms"]) == 1500
