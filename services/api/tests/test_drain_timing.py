"""A drain given rows logs one line of its size and the milliseconds of each step, the
only record production has of where a job end's seconds go."""

from __future__ import annotations

import inspect
import logging
import re
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from test_campaign_cells import _campaign, _trial

from ge_api.services import (
    analyze_stats,
    campaign_cells,
    comparison_verdicts,
    run_ends,
    score_projection,
)
from ge_core.ports.runner import RunStatus
from ge_core.process_logging import configure_process_logging
from ge_worker.settings import WorkerSettings

#: The drain's one line, every field present.
DRAIN_LINE = re.compile(
    r"score drain families=(\d+) jobs=(\d+) statements=(\d+) skip_ms=\d+"
    r" projection_ms=\d+ run_lock_ms=\d+ marks_ms=\d+ campaign_ms=\d+"
    r" comparisons_ms=\d+ total_ms=\d+"
)

#: Each process's root level: `ge_api/main.py` sets WARNING, the worker its settings'
#: level, the orchestrator `configure_process_logging`'s default.
PROCESS_ROOT_LEVELS = {
    "api": logging.WARNING,
    "worker": WorkerSettings.model_fields["log_level"].default,
    "orchestrator": inspect.signature(configure_process_logging)
    .parameters["level"]
    .default,
}


class _SerializationFailure(Exception):
    """A driver error with a transient SQLSTATE, which the drain retries."""

    sqlstate = "40001"


async def _end_a_job(session, job, caplog) -> list[str]:
    """Land a trial and end *job* in one commit; returns the drain lines it logged."""
    caplog.clear()
    await _trial(session, job, reward=0.5)
    job.status = job.terminal_status = RunStatus.SUCCEEDED
    await session.commit()
    return _drain_lines(caplog)


def _drain_lines(caplog) -> list[str]:
    """The drain lines *caplog* holds."""
    messages = [record.getMessage() for record in caplog.records]
    return [line for line in messages if DRAIN_LINE.fullmatch(line)]


def _fields(line: str) -> dict[str, int]:
    """The line's named numbers."""
    return {k: int(v) for k, v in (part.split("=") for part in line.split()[2:])}


@pytest.mark.parametrize("process", sorted(PROCESS_ROOT_LEVELS))
async def test_a_job_end_drain_logs_its_line_under_each_process_root_level(
    client, session, users, fake_catalogs, caplog, monkeypatch, process
) -> None:
    """A campaign job's end logs its family, its job and the statements it sent under
    the root level each process configures, the API's WARNING included."""
    _, jobs = await _campaign(client, session, fake_catalogs)
    sent: list[int] = []
    work = score_projection._drain

    async def counted(session, queued, tally):  # noqa: ANN001, ANN202
        """Run the drain's work under this test's own counter on its connection."""
        seen = [0]

        def count(*_args: object) -> None:
            """Count one statement the connection sends."""
            seen[0] += 1

        connection = (await session.connection()).sync_connection
        sa.event.listen(connection, "before_cursor_execute", count)
        try:
            return await work(session, queued, tally)
        finally:
            sa.event.remove(connection, "before_cursor_execute", count)
            sent.append(seen[0])

    monkeypatch.setattr(score_projection, "_drain", counted)
    root = logging.getLogger()
    before = root.level
    root.setLevel(PROCESS_ROOT_LEVELS[process])
    try:
        lines = await _end_a_job(session, jobs[0], caplog)
    finally:
        root.setLevel(before)

    assert [(f["families"], f["jobs"]) for f in map(_fields, lines)] == [(1, 1)]
    # `drain` sends nothing outside `_drain`, so its count equals this one exactly.
    assert [_fields(line)["statements"] for line in lines] == sent
    assert sent[0] > 1


async def test_each_step_counts_its_own_time_and_the_steps_sum_to_the_total(
    client, session, users, fake_catalogs, caplog, monkeypatch
) -> None:
    """Each of the six steps shows the time spent in it, a retried projection's failed
    attempt included, and on this clock the steps sum to total_ms exactly."""
    _, jobs = await _campaign(client, session, fake_catalogs)
    # The clock moves only inside steps, so no rounding or setup time is left over;
    # in production the sum is within rounding and the listener's setup.
    now = [0.0]
    monkeypatch.setattr(
        score_projection, "time", SimpleNamespace(monotonic=lambda: now[0])
    )

    def slow(module, name: str, seconds: float, fail_first: bool = False) -> None:
        """Make *module.name* take *seconds*, failing its first call transiently."""
        real, calls = getattr(module, name), [0]

        async def timed(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            """Spend the step's seconds, then fail once or run the real step."""
            now[0] += seconds
            calls[0] += 1
            if fail_first and calls[0] == 1:
                raise DBAPIError("SELECT 1", {}, _SerializationFailure())
            return await real(*args, **kwargs)

        monkeypatch.setattr(module, name, timed)

    slow(score_projection, "skip_unscored", 1)
    slow(score_projection, "project_changes", 2, fail_first=True)
    slow(run_ends, "runs_ended", 4)
    slow(analyze_stats, "mark_family_boards", 8)
    slow(campaign_cells, "follow_queued_jobs", 16)
    slow(comparison_verdicts, "follow_comparisons", 32)

    [line] = await _end_a_job(session, jobs[0], caplog)

    fields = _fields(line)
    steps = {step: fields[f"{step}_ms"] for step in score_projection.DRAIN_STEPS}
    assert steps == {
        "skip": 1000,
        "projection": 4000,
        "run_lock": 4000,
        "marks": 8000,
        "campaign": 16000,
        "comparisons": 32000,
    }
    assert sum(steps.values()) == fields["total_ms"]


async def test_a_drain_that_raises_still_logs_what_it_counted(
    client, session, users, fake_catalogs, caplog, monkeypatch
) -> None:
    """An error escaping the drain still logs its line, then reaches the caller."""
    _, jobs = await _campaign(client, session, fake_catalogs)

    async def failing(*_args) -> None:  # noqa: ANN002
        """Fail as a comparison step that raises does."""
        raise RuntimeError("comparisons failed")

    monkeypatch.setattr(comparison_verdicts, "follow_comparisons", failing)

    with pytest.raises(RuntimeError, match="comparisons failed"):
        await _end_a_job(session, jobs[0], caplog)
    await session.rollback()

    assert [(f["families"], f["jobs"]) for f in map(_fields, _drain_lines(caplog))] == [
        (1, 1)
    ]


async def test_a_failure_escaping_the_family_loop_still_logs_its_marks(
    client, session, users, fake_catalogs, caplog, monkeypatch
) -> None:
    """A failure the family loop does not catch, here in recording a failed projection,
    still logs the loop's time in marks_ms, then reaches the caller."""
    _, jobs = await _campaign(client, session, fake_catalogs)
    now = [0.0]
    monkeypatch.setattr(
        score_projection, "time", SimpleNamespace(monotonic=lambda: now[0])
    )

    async def failing_projection(*_args) -> None:  # noqa: ANN002
        """Spend two seconds, then fail as a projection that raises does."""
        now[0] += 2
        raise RuntimeError("projection failed")

    def failing_report(*_args, **_kwargs) -> None:  # noqa: ANN002, ANN003
        """Spend eight seconds, then fail where the loop records the failure."""
        now[0] += 8
        raise RuntimeError("failure report failed")

    monkeypatch.setattr(score_projection, "project_changes", failing_projection)
    monkeypatch.setattr(score_projection.logger, "warning", failing_report)

    with pytest.raises(RuntimeError, match="failure report failed"):
        await _end_a_job(session, jobs[0], caplog)
    await session.rollback()

    [line] = _drain_lines(caplog)
    fields = _fields(line)
    assert (fields["projection_ms"], fields["marks_ms"]) == (2000, 8000)
    assert fields["total_ms"] == 10000


async def test_a_drain_whose_rows_are_all_unscored_logs_no_families(
    client, session, users, fake_catalogs, caplog, monkeypatch
) -> None:
    """A call given rows that the unscored skip removes logs families=0 and its skip."""
    _, jobs = await _campaign(client, session, fake_catalogs)

    async def none_scored(*_args) -> list[object]:  # noqa: ANN002
        """Drop every row, as a family with nothing to score is dropped."""
        return []

    monkeypatch.setattr(score_projection, "skip_unscored", none_scored)

    lines = await _end_a_job(session, jobs[0], caplog)

    assert [(f["families"], f["jobs"]) for f in map(_fields, lines)] == [(0, 0)]
