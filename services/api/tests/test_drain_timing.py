"""A drain given rows logs one line of its size and the milliseconds of each step, the
only record production has of where a job end's seconds go."""

from __future__ import annotations

import inspect
import logging
import re
import time as clock
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_campaign_cells import _campaign, _trial
from test_custom_benchmark_rounds_api import (
    OWNER,
)
from test_custom_benchmark_rounds_api import (
    _benchmark as _score_benchmark,
)
from test_custom_benchmark_rounds_api import (
    _group as _score_group,
)
from test_custom_benchmark_rounds_api import (
    _trial as _score_trial,
)
from test_leaderboard_model_refresh import _settings as _model_settings
from test_run_ends import _slot

from ge_api.db import background
from ge_api.db.tables import ScoreRefreshQueue, Task, TrialOutcome, User
from ge_api.services import (
    analyze_rebuild,
    analyze_stats,
    campaign_cells,
    comparison_verdicts,
    leaderboard_model_refresh,
    run_ends,
    score_projection,
)
from ge_api.services.pass_timing import DRAIN_BOARD_TIMING
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus
from ge_core.process_logging import configure_process_logging
from ge_worker.settings import WorkerSettings

#: The drain's one line, every field present.
DRAIN_LINE = re.compile(
    r"score drain families=(\d+) jobs=(\d+) statements=(\d+) skip_ms=\d+"
    r" projection_ms=\d+ run_lock_ms=\d+ marks_ms=\d+ campaign_ms=\d+"
    r" comparisons_ms=\d+ total_ms=\d+ family_lock_ms=\d+ turn_lock_ms=\d+"
    r" owner_lock_ms=\d+"
    r" holdings_ms=\d+ mark_select_ms=\d+ mark_write_ms=\d+ owners=\d+"
    r" setup_rows=\d+ db_ms=\d+ projection_to_commit_ms=\d+"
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


async def _benchmark_with_a_model_setup(session):
    """A committed benchmark run and setup that a later score drain marks."""
    session.add(User(user_id=OWNER, role=Role.CONTRIBUTOR))
    await session.flush()
    benchmark, tasks = await _score_benchmark(session, count=1)
    group = await _score_group(session, benchmark, tasks)
    await session.commit()
    await _model_settings(session, benchmark, tasks)
    await session.commit()
    return group, tasks[0]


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

    [line] = _drain_lines(caplog)
    fields = _fields(line)
    assert (fields["families"], fields["jobs"]) == (1, 1)
    assert fields["projection_to_commit_ms"] == 0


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


async def test_real_mark_phases_and_commit_window_are_measured(
    isolated_engine, caplog, monkeypatch
) -> None:
    """Measure the lock, selection, write and commit laps on a real owner."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as session:
        group, task = await _benchmark_with_a_model_setup(session)
        caplog.clear()
        offset = [0.0]
        projected = [False]
        after_projection = [0.0]
        injected = {
            "family_lock": 0.0,
            "turn_lock": 0.0,
            "owner_lock": 0.0,
            "holdings": 0.0,
            "mark_select": 0.0,
            "mark_write": 0.0,
        }
        real_monotonic = clock.monotonic
        monkeypatch.setattr(
            score_projection,
            "time",
            SimpleNamespace(monotonic=lambda: real_monotonic() + offset[0]),
        )

        def spend(phase: str, seconds: float) -> None:
            """Add a controlled delay while retaining real cursor elapsed time."""
            offset[0] += seconds
            injected[phase] += seconds
            if projected[0]:
                after_projection[0] += seconds

        real_family_lock = score_projection.lock_families
        family_lock_state: list[tuple[bool, bool]] = []

        async def delayed_family_lock(session, families):
            """Delay the drain's first family lock before board timing starts."""
            draining = bool(session.info.get(score_projection.DRAINING_KEY))
            board_not_started = DRAIN_BOARD_TIMING.get() is None
            if draining and board_not_started:
                family_lock_state.append((draining, board_not_started))
                spend("family_lock", 1.75)
            return await real_family_lock(session, families)

        monkeypatch.setattr(score_projection, "lock_families", delayed_family_lock)

        project = score_projection.project_changes
        failed_cursor_states: list[str | None] = []

        async def projected_changes(session, changes):
            """Exercise one rolled-back database error, then run the real projection."""
            if not failed_cursor_states:
                connection = (await session.connection()).sync_connection
                statement = "SELECT 1 / 0"

                def delay_failed_cursor(_conn, _cursor, sql, *_args) -> None:
                    """Add four seconds inside this statement's cursor interval."""
                    if sql == statement:
                        offset[0] += 4.0

                sa.event.listen(
                    connection, "before_cursor_execute", delay_failed_cursor
                )
                try:
                    async with session.begin_nested():
                        await session.execute(sa.text(statement))
                except DBAPIError as exc:
                    failed_cursor_states.append(getattr(exc.orig, "sqlstate", None))
                finally:
                    sa.event.remove(
                        connection, "before_cursor_execute", delay_failed_cursor
                    )
            rows = await project(session, changes)
            projected[0] = True
            return rows

        monkeypatch.setattr(score_projection, "project_changes", projected_changes)

        def spend_in(module, name: str, phase: str, seconds: float) -> None:
            """Add time around *module.name* while its real database work still runs."""
            real = getattr(module, name)

            async def timed(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
                """Spend this phase's controlled time, then call the real operation."""
                if DRAIN_BOARD_TIMING.get() is not None:
                    spend(phase, seconds)
                return await real(*args, **kwargs)

            monkeypatch.setattr(module, name, timed)

        spend_in(score_projection, "lock_runs", "turn_lock", 1.0)
        spend_in(analyze_stats, "lock_owners", "owner_lock", 1.25)
        spend_in(analyze_stats, "family_owners", "holdings", 1.5)
        spend_in(analyze_stats, "_storing", "mark_select", 2.0)
        spend_in(leaderboard_model_refresh, "mark_setups", "mark_write", 2.5)

        _job, trial = await _score_trial(session, group, task, reward=0.5)
        await session.commit()

        assert failed_cursor_states == ["22012"]
        assert family_lock_state == [(True, True)]
        assert all(injected.values())
        [line] = _drain_lines(caplog)
        fields = _fields(line)
        assert fields["family_lock_ms"] >= round(injected["family_lock"] * 1000)
        assert fields["turn_lock_ms"] >= round(injected["turn_lock"] * 1000)
        assert fields["owner_lock_ms"] >= round(injected["owner_lock"] * 1000)
        assert fields["holdings_ms"] >= round(injected["holdings"] * 1000)
        assert fields["mark_select_ms"] >= round(injected["mark_select"] * 1000)
        assert fields["mark_write_ms"] >= round(injected["mark_write"] * 1000)
        assert fields["owners"] == 1
        assert fields["setup_rows"] == 1
        assert fields["db_ms"] >= 4000
        assert fields["projection_to_commit_ms"] >= round(after_projection[0] * 1000)
        assert fields["projection_to_commit_ms"] > 0

        assert (
            await session.scalar(
                sa.select(TrialOutcome.trial_id).where(
                    TrialOutcome.trial_id == trial.trial_id
                )
            )
            == trial.trial_id
        )
        assert (
            await session.scalar(
                sa.select(ScoreRefreshQueue.queue_id).where(
                    ScoreRefreshQueue.task_org == task.org,
                    ScoreRefreshQueue.task_name == task.name,
                )
            )
            is None
        )


async def test_a_retry_uses_the_earliest_projection_that_survives_its_savepoint(
    isolated_engine, caplog, monkeypatch
) -> None:
    """A failed mark's projection is discarded before later family times are merged."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as session:
        session.add(User(user_id=OWNER, role=Role.CONTRIBUTOR))
        await session.flush()
        benchmark, tasks = await _score_benchmark(session, count=2)
        group = await _score_group(session, benchmark, tasks)
        await session.commit()
        await _model_settings(session, benchmark, tasks)
        await session.commit()
        first, second = sorted(tasks, key=lambda task: (task.org, task.name))
        first_family, second_family = (first.org, first.name), (second.org, second.name)
        trials = []
        for task in tasks:
            _job, trial = await _score_trial(session, group, task, reward=0.5)
            trials.append(trial)

        caplog.clear()
        now = [0.0]
        monkeypatch.setattr(
            score_projection, "time", SimpleNamespace(monotonic=lambda: now[0])
        )
        projection_order: list[tuple[str, str]] = []
        real_project = score_projection.project_changes

        async def checkpointed_project(session, changes):
            """Run a real family projection, then advance its completion checkpoint."""
            rows = await real_project(session, changes)
            projection_order.append((changes[0][0], changes[0][1]))
            now[0] += 10.0
            return rows

        monkeypatch.setattr(score_projection, "project_changes", checkpointed_project)
        real_mark = analyze_stats.mark_family_boards
        failed_first_mark = [False]

        async def fail_first_mark(session, families, *args, **kwargs):
            """Roll back the first family's initial projection once, then retry."""
            owners = await real_mark(session, families, *args, **kwargs)
            if first_family in families and not failed_first_mark[0]:
                failed_first_mark[0] = True
                raise DBAPIError("SELECT 1", {}, _SerializationFailure())
            return owners

        monkeypatch.setattr(analyze_stats, "mark_family_boards", fail_first_mark)
        monkeypatch.setattr(score_projection, "can_drain", lambda: False)

        await score_projection.project_pending(session)
        assert failed_first_mark == [True]
        assert projection_order == [first_family, first_family, second_family]
        now[0] = 50.0
        await session.commit()

        [line] = _drain_lines(caplog)
        fields = _fields(line)
        assert fields["projection_to_commit_ms"] == 30000
        trial_ids = {trial.trial_id for trial in trials}
        persisted = set(
            (
                await session.scalars(
                    sa.select(TrialOutcome.trial_id).where(
                        TrialOutcome.trial_id.in_(trial_ids)
                    )
                )
            ).all()
        )
        assert persisted == trial_ids


async def test_a_drain_without_a_successful_projection_has_no_commit_window(
    isolated_engine, caplog, monkeypatch
) -> None:
    """Failed projection attempts keep their queue rows and log a zero commit lap."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as session:
        group, task = await _benchmark_with_a_model_setup(session)
        caplog.clear()
        attempts = [0]

        async def fail_projection(*_args, **_kwargs):  # noqa: ANN002, ANN003
            """Fail each isolated projection with the transient database state."""
            attempts[0] += 1
            raise DBAPIError("SELECT 1", {}, _SerializationFailure())

        monkeypatch.setattr(score_projection, "project_changes", fail_projection)
        _job, trial = await _score_trial(session, group, task, reward=0.5)
        await session.commit()

        [line] = _drain_lines(caplog)
        fields = _fields(line)
        assert attempts[0] == score_projection.TRANSIENT_ATTEMPTS
        assert fields["projection_to_commit_ms"] == 0
        assert (
            await session.scalar(
                sa.select(TrialOutcome.trial_id).where(
                    TrialOutcome.trial_id == trial.trial_id
                )
            )
            is None
        )
        queued = (
            await session.scalars(
                sa.select(ScoreRefreshQueue).where(
                    ScoreRefreshQueue.task_org == task.org,
                    ScoreRefreshQueue.task_name == task.name,
                )
            )
        ).all()
        assert any(row.job_id == trial.job_id for row in queued)
        assert all(row.failed_at is not None for row in queued)


async def test_a_successful_drain_does_not_report_a_commit_on_outer_rollback(
    isolated_engine, caplog
) -> None:
    """A successful projection waits for the enclosing transaction's outcome."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as session:
        group, task = await _benchmark_with_a_model_setup(session)
        caplog.clear()
        await _score_trial(session, group, task, reward=0.5)
        await score_projection.project_pending(session)
        assert not _drain_lines(caplog)

        await session.rollback()

    [line] = _drain_lines(caplog)
    fields = _fields(line)
    assert fields["jobs"] == 1
    assert fields["projection_to_commit_ms"] == 0


async def test_a_held_projection_logs_an_arrival_then_its_run_end_asks_once(
    isolated_engine, caplog, monkeypatch
) -> None:
    """A held projection logs an owner arrival. The run's end asks once."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as session:
        group, task = await _benchmark_with_a_model_setup(session)
        started = []

        async def start(kind, owner, run_finished):
            """Count the starts produced by the held write and its run's end."""
            started.append((kind, owner, run_finished))

        monkeypatch.setattr(analyze_rebuild, "_starter", start)
        caplog.clear()
        job, _trial_row = await _score_trial(session, group, task, reward=0.5)
        job.status = RunStatus.RUNNING
        await _slot(session, group, task, job)
        await session.commit()
        await background.drain_beside()
        assert started == []
        assert [
            r.getMessage()
            for r in caplog.records
            if r.name == analyze_rebuild._ask_line.name
        ] == [
            f"analyze held score kind=benchmark owner={group.custom_benchmark_id} "
            "arrivals=1"
        ]

        caplog.clear()
        job.status = job.terminal_status = RunStatus.SUCCEEDED
        await session.commit()
        await background.drain_beside()
        assert started == [("benchmark", group.custom_benchmark_id, True)]
        assert [
            r.getMessage()
            for r in caplog.records
            if r.name == analyze_rebuild._ask_line.name
        ] == [
            f"analyze rebuild ask kind=benchmark owner={group.custom_benchmark_id} "
            "reasons=run_completion gap_bypass=true"
        ]


async def test_task_insert_and_removal_log_their_exact_rebuild_reasons(
    isolated_engine, caplog
) -> None:
    """A task version insert adds family data, while its delete removes data."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as session:
        group, task = await _benchmark_with_a_model_setup(session)
        await _score_trial(session, group, task, reward=0.5)
        await session.commit()

        added = Task(
            org=task.org,
            name=task.name,
            version=task.version + 1,
            digest=f"sha256:{uuid4().hex}{uuid4().hex}",
            archive_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
            contributor_id=task.contributor_id,
            title=task.title,
        )
        caplog.clear()
        session.add(added)
        await session.commit()
        await background.drain_beside()
        data_asks = [
            record.getMessage()
            for record in caplog.records
            if record.name == analyze_rebuild._ask_line.name
        ]

        caplog.clear()
        await session.delete(added)
        await session.commit()
        await background.drain_beside()
        removal_asks = [
            record.getMessage()
            for record in caplog.records
            if record.name == analyze_rebuild._ask_line.name
        ]

    expected_prefix = (
        f"analyze rebuild ask kind=benchmark owner={group.custom_benchmark_id} "
    )
    assert (data_asks, removal_asks) == (
        [expected_prefix + "reasons=score_data gap_bypass=false"],
        [expected_prefix + "reasons=removal gap_bypass=false"],
    )
