"""A rebuild pass logs one line of its size and the milliseconds of each phase and of
each kind of work in them, the only record of where a pass's seconds go."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import leaderboard_groups_support as seed_support
import pytest
import sqlalchemy as sa
from analyze_board_support import _scored
from analyze_hold_during_run_support import LATE, _going_run
from custom_benchmark_rounds_api_support import _benchmark, _trial
from drain_timing_support import PROCESS_ROOT_LEVELS
from leaderboard_groups_support import seed_board_evidence
from leaderboard_model_refresh_support import _settings
from public_analysis_support import _labelled, _pass
from sqlalchemy.ext.asyncio import AsyncSession
from test_analyze_board_public import _dataset, _group, _round
from test_leaderboard_model_lifetime import _setup
from test_run_ends import _slot

from ge_api import cli
from ge_api.db.tables import AnalyzeGroupStats, ScoreRefreshQueue, TrialOutcome
from ge_api.services import (
    analyze_rebuild,
    analyze_stats,
    leaderboard_model_groups,
    leaderboard_model_refresh,
    pass_timing,
    public_benchmarks,
)
from ge_api.services.analyze_rebuild import LISTING, RebuildPass, rebuild_all_marked
from ge_api.testing import drain_score_queue, worker_sessions
from scripts import time_board_rebuild

#: The pass's one line, every field present.
REBUILD_LINE = re.compile(
    r"analyze rebuild kind=(\w+) owner=([0-9a-f-]{36}) again=(\d+) groups=(\d+)"
    r" partitions=(\d+) held=(\d+) setups=(\d+)"
    r" mark_score=\d+ mark_data=\d+ mark_definition=\d+"
    r" listing_hold_analysis=\d+ listing_hold_measures=\d+ groups_ms=\d+ judge_ms=\d+"
    r" setups_ms=\d+ listing_ms=\d+ rounds_ms=\d+ other_ms=\d+"
    r" total_ms=\d+"
    r" lock_ms=\d+ leaderboard_ms=\d+ selection_ms=\d+ descriptive_ms=\d+"
    r" statistics_ms=\d+ sectors_ms=\d+ clean_ms=\d+ page_ms=\d+ parts_ms=\d+"
    r" inputs_ms=\d+ keys_ms=\d+ setup_wait_ms=\d+"
)


def _lines(caplog) -> list[str]:
    """The pass lines *caplog* holds."""
    messages = [record.getMessage() for record in caplog.records]
    return [line for line in messages if REBUILD_LINE.fullmatch(line)]


def _fields(line: str) -> dict[str, Any]:
    """The line's named values: the kind and owner as text, the rest as numbers."""
    pairs = (part.split("=") for part in line.split()[2:])
    return {k: v if k in ("kind", "owner") else int(v) for k, v in pairs}


def _the_pass(caplog) -> dict[str, Any]:
    """The one pass line *caplog* holds, as fields."""
    [line] = _lines(caplog)
    return _fields(line)


def _fake_clock(monkeypatch) -> list[float]:
    """Replace the pass clock with one that moves only when a test moves it."""
    now = [0.0]
    monkeypatch.setattr(pass_timing, "time", SimpleNamespace(monotonic=lambda: now[0]))
    return now


def _slow(monkeypatch, module, name, now, seconds, fail=False) -> list[tuple]:
    """Make the async *module.name* spend *seconds* of the fake clock, then fail or run
    the real one; returns the calls it gets."""
    real, calls = getattr(module, name), []

    async def timed(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        """Record the call, spend the seconds, then fail or run the real function."""
        calls.append(args)
        now[0] += seconds
        if fail:
            raise RuntimeError(f"{name} failed")
        return await real(*args, **kwargs)

    monkeypatch.setattr(module, name, timed)
    return calls


def _slow_sync(monkeypatch, module, name, now, seconds, fail=False) -> list[tuple]:
    """As `_slow` for a plain function, which the build runs in a thread."""
    real, calls = getattr(module, name), []

    def timed(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        """Record the call, spend the seconds, then fail or run the real function."""
        calls.append(args)
        now[0] += seconds
        if fail:
            raise RuntimeError(f"{name} failed")
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, timed)
    return calls


def _slow_locks(monkeypatch, now, seconds) -> list[str]:
    """Make each group board lock (key `analyze:<benchmark>/<group>`, not the judge's)
    spend *seconds* of the fake clock; returns the keys it took."""
    # Review finding shown invalid: a key that stops matching fails the caller's
    # `min(counted.values()) >= 1` guard, which prints the locks seen, not silently.
    real, sent = AsyncSession.execute, []

    async def timed(self, statement, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        """Spend the seconds on a group lock statement, then run it."""
        params = statement.compile().params if hasattr(statement, "compile") else {}
        keys = [v for v in params.values() if str(v).startswith("analyze:")]
        if keys:
            sent.extend(keys)
            now[0] += seconds
        return await real(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", timed)
    return sent


async def _marked_benchmark(session):
    """A scored benchmark whose boards wait for a pass: the drain has run, the rebuild
    has not."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session, rebuild=False)
    return benchmark


@pytest.mark.parametrize("process", sorted(PROCESS_ROOT_LEVELS))
async def test_a_pass_over_a_saved_group_logs_one_line_under_each_process_root_level(
    session, users, caplog, process
) -> None:
    """Building a saved group with `rebuild_all_marked` logs one line for its owner,
    under the root level each process configures, the API's WARNING included."""
    benchmark = await _marked_benchmark(session)
    root = logging.getLogger()
    before = root.level
    root.setLevel(PROCESS_ROOT_LEVELS[process])
    try:
        caplog.clear()
        await rebuild_all_marked(worker_sessions(session))
    finally:
        root.setLevel(before)

    found = [_fields(line) for line in _lines(caplog)]
    assert [(f["kind"], f["owner"], f["groups"]) for f in found] == [
        ("benchmark", str(benchmark.benchmark_id), 1)
    ]
    assert found[0]["mark_data"] > 0


async def test_timing_samples_one_pass_when_the_owner_needs_another(
    isolated_engine, monkeypatch
) -> None:
    """A pass reporting more work still produces one sample for its timing case."""
    rebuild_owner = analyze_rebuild.rebuild_owner
    first = True

    async def remark_once(sessions, kind, owner_id):
        """Let each pass run and report a new mark on the first result."""
        nonlocal first
        rebuilt = await rebuild_owner(sessions, kind, owner_id)
        if first:
            first = False
            return replace(rebuilt, again=True)
        return rebuilt

    monkeypatch.setattr(analyze_rebuild, "rebuild_owner", remark_once)
    samples = await time_board_rebuild.measure(
        isolated_engine.url.render_as_string(hide_password=False),
        configurations=2,
        tasks=2,
        repetitions=1,
    )
    assert [(case, rep, fields["again"]) for case, rep, fields in samples] == [
        ("cold build", 1, "1"),
        ("rebuild, nothing new", 1, "0"),
        ("one more score", 1, "0"),
    ]


async def test_each_phase_counts_its_own_time_and_the_phases_sum_to_the_total(
    session, users, caplog, monkeypatch
) -> None:
    """Each phase shows the time spent in it and the time between them shows as other;
    on this clock groups, judge, setups and other sum to total_ms exactly."""
    await _marked_benchmark(session)
    now = _fake_clock(monkeypatch)
    group = _slow(monkeypatch, analyze_stats, "_refresh_benchmark_group", now, 1)
    judge = _slow(monkeypatch, analyze_stats, "_refresh_judge", now, 2)
    setups = _slow(monkeypatch, analyze_stats, "rebuild_model_group_settings", now, 4)
    between = _slow(monkeypatch, analyze_stats, "_remarked", now, 8)
    caplog.clear()

    await rebuild_all_marked(worker_sessions(session))

    fields = _the_pass(caplog)
    assert [fields[f"{p}_ms"] for p in ("groups", "judge", "setups", "other")] == [
        1000 * len(group),
        2000 * len(judge),
        4000 * len(setups),
        8000 * len(between),
    ]
    assert min(len(group), len(judge), len(setups), len(between)) >= 1
    assert (
        sum(fields[f"{p}_ms"] for p in ("groups", "judge", "setups", "other"))
        == fields["total_ms"]
    )


async def test_the_logged_phases_still_sum_to_the_logged_total_when_each_rounds_up(
    session, users, caplog, monkeypatch
) -> None:
    """Three phases of 0.6 ms each log as 1 ms each, so the logged total is their 3 ms,
    not the 2 ms its own rounding gives, and other is never negative."""
    await _marked_benchmark(session)
    now = _fake_clock(monkeypatch)
    for name in ("_refresh_benchmark_group", "_refresh_judge"):
        _slow(monkeypatch, analyze_stats, name, now, 0.0006)
    _slow(monkeypatch, analyze_stats, "rebuild_model_group_settings", now, 0.0006)
    caplog.clear()

    await rebuild_all_marked(worker_sessions(session))

    fields = _the_pass(caplog)
    phases = [fields[f"{p}_ms"] for p in ("groups", "judge", "setups", "other")]
    assert phases == [1, 1, 1, 0]
    assert fields["total_ms"] == 3


async def test_passes_open_at_once_in_one_loop_keep_their_own_laps_and_counts(
    caplog, monkeypatch
) -> None:
    """Two passes overlap without nesting, the first ending while the second is open;
    each line holds only its own laps and counts."""
    now = _fake_clock(monkeypatch)
    first_lapped, second_open, first_done = (asyncio.Event() for _ in range(3))
    one, two = UUID(int=1), UUID(int=2)

    async def first() -> None:
        """Lap groups, wait for the second pass to open, count a group and end."""
        with pass_timing.timed_pass("benchmark", one):
            with pass_timing.pass_lap("groups"):
                now[0] += 1
            first_lapped.set()
            await second_open.wait()
            pass_timing.pass_count("groups")
            pass_timing.pass_marks(
                {
                    UUID(int=3): ("digest-a", "score"),
                    UUID(int=4): ("digest-b", "data"),
                    UUID(int=5): ("digest-c", "definition"),
                    UUID(int=6): ("digest-d", "data"),
                }
            )
        first_done.set()

    async def second() -> None:
        """Open while the first is open, then lap judge and count held after it ends."""
        await first_lapped.wait()
        with pass_timing.timed_pass("benchmark", two):
            second_open.set()
            await first_done.wait()
            with pass_timing.pass_lap("judge"):
                now[0] += 2
            pass_timing.pass_count("held")

    caplog.clear()
    await asyncio.gather(first(), second())

    lines = {f["owner"]: f for f in map(_fields, _lines(caplog))}
    a, b = lines[str(one)], lines[str(two)]
    assert [a["groups_ms"], a["judge_ms"], a["groups"], a["held"]] == [1000, 0, 1, 0]
    assert [b["groups_ms"], b["judge_ms"], b["groups"], b["held"]] == [0, 2000, 0, 1]
    assert [a[f"mark_{why}"] for why in ("score", "data", "definition")] == [1, 2, 1]
    assert [b[f"mark_{why}"] for why in ("score", "data", "definition")] == [0, 0, 0]


async def test_each_step_counts_its_own_time(
    session, users, caplog, monkeypatch
) -> None:
    """Every step of a group build shows the time spent in the work its lap wraps, and
    no other step's field moves with it."""
    await _marked_benchmark(session)
    now = _fake_clock(monkeypatch)
    locks = _slow_locks(monkeypatch, now, 1)
    calls = {
        "leaderboard": _slow(
            monkeypatch, analyze_stats, "benchmark_leaderboard", now, 2
        ),
        "selection": _slow_sync(monkeypatch, analyze_stats, "_selection", now, 4),
        "descriptive": _slow_sync(
            monkeypatch, analyze_stats, "_with_intervals", now, 8
        ),
        "statistics": _slow_sync(
            monkeypatch, analyze_stats, "group_statistics", now, 16
        ),
        "sectors": _slow_sync(monkeypatch, analyze_stats, "board_sectors", now, 32),
        "clean": _slow_sync(monkeypatch, analyze_stats, "clean", now, 64),
        "page": _slow(monkeypatch, analyze_stats, "scores_state", now, 128),
        "parts": _slow(monkeypatch, analyze_stats, "store_parts", now, 256),
        "inputs": _slow(monkeypatch, analyze_stats, "store_inputs", now, 512),
    }
    seconds = {step: 2**index for index, step in enumerate(["lock", *calls])}
    caplog.clear()

    await rebuild_all_marked(worker_sessions(session))

    fields = _the_pass(caplog)
    counted = {"lock": len(locks)} | {step: len(found) for step, found in calls.items()}
    assert min(counted.values()) >= 1, (counted, locks)
    assert {step: fields[f"{step}_ms"] for step in counted} == {
        step: 1000 * seconds[step] * count for step, count in counted.items()
    }
    assert fields["partitions"] == len(calls["clean"])
    steps_ms = sum(fields[f"{step}_ms"] for step in counted)
    assert steps_ms == fields["groups_ms"] + fields["judge_ms"] + fields["setups_ms"]


async def test_a_step_that_raises_still_logs_its_time_and_the_pass_goes_on(
    session, users, caplog, monkeypatch
) -> None:
    """A group's statistics that raise are kept as the rebuild keeps them, a logged
    failure and a kept mark; the pass's line shows the time the failed step spent."""
    await _marked_benchmark(session)
    now = _fake_clock(monkeypatch)
    _slow_sync(monkeypatch, analyze_stats, "group_statistics", now, 1, fail=True)
    caplog.clear()

    await rebuild_all_marked(worker_sessions(session))

    fields = _the_pass(caplog)
    assert (fields["statistics_ms"], fields["groups"], fields["partitions"]) == (
        1000,
        1,
        0,
    )


async def test_an_error_outside_the_steps_logs_the_line_and_reaches_the_caller(
    session, users, caplog, monkeypatch
) -> None:
    """A failure after the group steps ends the pass with an error, and the line holds
    what was counted until then."""
    await _marked_benchmark(session)
    now = _fake_clock(monkeypatch)
    _slow(monkeypatch, analyze_stats, "_remarked", now, 3, fail=True)
    caplog.clear()

    with pytest.raises(RuntimeError, match="_remarked failed"):
        await rebuild_all_marked(worker_sessions(session))
    await session.rollback()

    fields = _the_pass(caplog)
    assert (fields["groups"], fields["other_ms"], fields["total_ms"]) == (1, 3000, 3000)


async def test_a_board_held_for_a_run_going_is_counted_and_builds_no_statistics(
    session, users, caplog
) -> None:
    """With a run still going, a score mark leaves the built board held: the pass
    counts it and runs none of the statistics."""
    _, tasks, launch, _ = await _going_run(session)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    await session.flush()
    caplog.clear()

    await drain_score_queue(session)

    fields = _the_pass(caplog)
    assert (fields["held"], fields["statistics_ms"], fields["mark_score"]) == (1, 0, 1)


async def test_a_dataset_pass_logs_the_same_line_with_its_own_locks_and_reads(
    session, users, caplog, monkeypatch
) -> None:
    """A dataset owner logs the line with kind=dataset; its group's lock and board read
    count as lock and leaderboard time, and its judge's lock does not."""
    dataset, members, _ = await _dataset(session)
    await _group(session, dataset, members)
    await _round(session, members)
    await drain_score_queue(session, rebuild=False)
    now = _fake_clock(monkeypatch)
    locks = _slow(monkeypatch, analyze_stats, "_lock_dataset", now, 1)
    reads = _slow(monkeypatch, analyze_stats, "score_saved_group", now, 2)
    caplog.clear()

    await rebuild_all_marked(worker_sessions(session))

    fields = _the_pass(caplog)
    assert (fields["kind"], fields["owner"], fields["groups"]) == (
        "dataset",
        str(dataset),
        1,
    )
    assert fields["mark_data"] > 0
    # A lock in each of the header's, group's and judge's steps: only the group's is
    # lock time, and the header's is rounds time.
    assert len(locks) == 3
    assert (fields["lock_ms"], fields["rounds_ms"]) == (1000, 1000)
    assert fields["leaderboard_ms"] == 2000 * len(reads)


async def test_a_dataset_rounds_header_counts_its_mark(session, users, caplog) -> None:
    """A dataset with no group still contributes its rounds header's mark."""
    dataset, members, _ = await _dataset(session)
    await _round(session, members)
    await drain_score_queue(session, rebuild=False)
    caplog.clear()

    with pass_timing.timed_pass("dataset", dataset):
        await analyze_stats._rebuild_rounds_header(worker_sessions(session), dataset)

    fields = _the_pass(caplog)
    assert (fields["kind"], fields["owner"], fields["mark_data"]) == (
        "dataset",
        str(dataset),
        1,
    )


async def test_a_dirty_dataset_setup_is_counted_too(
    session, users, caplog, monkeypatch
) -> None:
    """The other kind of setup, a public dataset's, shows setups=1 and its lock wait as
    setup_wait_ms under kind=dataset."""
    _, context = await _setup(session, "public", evidence=True)
    await leaderboard_model_refresh.mark_setups(session, "dataset", [context.row.id])
    now = _fake_clock(monkeypatch)
    waits = _slow(monkeypatch, leaderboard_model_refresh, "lock_setup", now, 1)
    caplog.clear()

    await rebuild_all_marked(worker_sessions(session))

    fields = _the_pass(caplog)
    assert len(waits) == 1
    assert (fields["kind"], fields["setups"], fields["setup_wait_ms"]) == (
        "dataset",
        1,
        1000,
    )
    assert (fields["mark_data"], fields["mark_definition"], fields["mark_score"]) == (
        1,
        0,
        0,
    )


async def test_the_seeding_helper_writes_what_the_app_writes(session, users) -> None:
    """Seeded at 2 configurations by 3 tasks, the trials drain through the app's own
    projection and build a board of 2 rows and 3 tasks, with no row put in by hand."""
    benchmark, _, _ = await seed_board_evidence(session, 2, 3)
    assert not list(await session.scalars(sa.select(ScoreRefreshQueue)))
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(TrialOutcome)) == 6
    )

    await rebuild_all_marked(worker_sessions(session))

    [(page, tasks)] = (
        await session.execute(
            sa.select(AnalyzeGroupStats.page, AnalyzeGroupStats.task_ids).where(
                AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id
            )
        )
    ).all()
    assert (len(page["items"]), len(tasks)) == (2, 3)


async def test_the_seeding_helper_analyses_the_tables_the_projection_reads(
    session, users, monkeypatch
) -> None:
    """At the drain, the planner's row estimate for each table the projection reads
    whole equals its seeded row count, so the ANALYZE ran after the seed's inserts."""
    # Spelled out, not EVIDENCE_TABLES: the helper's own list would pass whatever it
    # analyzes (review finding shown invalid, 2026-11-19).
    names = ["job_submissions", "jobs", "tasks", "trial_rewards", "trials"]
    at_drain: list[dict[str, tuple[int, int]]] = []
    drain = seed_support.drain_score_queue

    async def spy(sess: AsyncSession, **kwargs: Any) -> None:
        """Record each table's (estimated, counted) rows, then run the real drain."""
        estimates = await sess.execute(
            sa.text(
                "SELECT relname::text, reltuples::bigint FROM pg_class "
                "WHERE relnamespace = current_schema()::regnamespace "
                "AND relname::text = ANY(:names)"
            ),
            {"names": names},
        )
        rows = {}
        for name, estimated in estimates.all():
            counted = await sess.scalar(sa.text(f'SELECT count(*) FROM "{name}"'))
            rows[name] = (estimated, counted)
        at_drain.append(rows)
        await drain(sess, **kwargs)

    monkeypatch.setattr(seed_support, "drain_score_queue", spy)
    await seed_board_evidence(session, 2, 3)
    [rows] = at_drain
    assert sorted(rows) == names
    assert all(
        counted > 0 and estimated == counted for estimated, counted in rows.values()
    ), rows


async def _time_one_benchmark_pass(session, benchmark_id: UUID) -> None:
    """Time the owner activity once for assertions on an individual pass."""
    with pass_timing.timed_pass("benchmark", benchmark_id) as tally:
        result = await analyze_rebuild.rebuild_owner(
            worker_sessions(session), "benchmark", benchmark_id
        )
        tally.counts["again"] = int(result.again)


async def test_a_dirty_model_setup_is_counted_with_its_lock_wait_and_page_read(
    session, users, caplog, monkeypatch
) -> None:
    """A setup built in the pass shows setups=1, the wait for its lock as setup_wait_ms
    and its page read as leaderboard_ms, all inside the pass's setups phase."""
    benchmark, tasks = await _benchmark(session, 1)
    await _settings(session, benchmark, tasks)
    now = _fake_clock(monkeypatch)
    waits = _slow(monkeypatch, leaderboard_model_refresh, "lock_setup", now, 1)
    reads = _slow(monkeypatch, leaderboard_model_groups, "model_group_page", now, 2)
    caplog.clear()

    await _time_one_benchmark_pass(session, benchmark.benchmark_id)

    fields = _the_pass(caplog)
    assert (len(waits), len(reads)) == (1, 1)
    assert (fields["setups"], fields["setup_wait_ms"], fields["leaderboard_ms"]) == (
        1,
        1000,
        2000,
    )
    assert fields["setups_ms"] == 3000
    assert fields["mark_definition"] == 1


async def test_a_setup_whose_build_fails_still_counts_with_the_time_it_took(
    session, users, caplog, monkeypatch
) -> None:
    """A setup counts once its build starts, a failed one too as a failed group step
    does; its time stays in setups_ms and the pass goes on."""
    benchmark, tasks = await _benchmark(session, 1)
    await _settings(session, benchmark, tasks)
    now = _fake_clock(monkeypatch)
    builds = _slow(
        monkeypatch,
        leaderboard_model_refresh,
        "build_model_group_settings",
        now,
        3,
        fail=True,
    )
    caplog.clear()

    await rebuild_all_marked(worker_sessions(session))

    fields = _the_pass(caplog)
    assert len(builds) == 1
    assert (fields["setups"], fields["setups_ms"]) == (1, 3000)


async def test_the_rounds_store_counts_its_own_time(
    session, users, caplog, monkeypatch
) -> None:
    """The rounds store's lap is rounds_ms, apart from the other phases."""
    benchmark, tasks = await _benchmark(session, 1)
    await _settings(session, benchmark, tasks)
    now = _fake_clock(monkeypatch)
    stores = _slow(monkeypatch, analyze_stats, "_store_benchmark_rounds", now, 5)
    caplog.clear()
    await _time_one_benchmark_pass(session, benchmark.benchmark_id)
    fields = _the_pass(caplog)
    assert len(stores) == 1
    assert fields["rounds_ms"] == 5000


async def test_the_cli_logs_the_worker_line_for_the_board_then_the_listing(
    session, users, caplog, monkeypatch
) -> None:
    """The command's own passes log the worker's line each: the board's groups, then the
    listing's refresh counted as listing_ms."""
    benchmark = await _marked_benchmark(session)
    owner = benchmark.benchmark_id
    now = _fake_clock(monkeypatch)
    listings = _slow(monkeypatch, public_benchmarks, "refresh_listed", now, 3)
    real_rebuild = cli.rebuild_owner

    async def mark_arrived(*args):  # noqa: ANN002, ANN202
        """Run the real pass, then report that a mark arrived during it."""
        await real_rebuild(*args)
        return RebuildPass(again=True)

    monkeypatch.setattr(cli, "rebuild_owner", mark_arrived)
    monkeypatch.setattr(cli, "get_sessionmaker", lambda: worker_sessions(session))
    monkeypatch.setattr(cli, "_asked_passes", {(LISTING, owner), ("benchmark", owner)})
    caplog.clear()

    await cli._run_asked_passes()

    board, listing = (_fields(line) for line in _lines(caplog))
    assert len(listings) == 1
    assert (board["kind"], board["groups"], board["listing_ms"]) == ("benchmark", 1, 0)
    assert (listing["kind"], listing["owner"]) == (LISTING, str(owner))
    assert (listing["listing_ms"], listing["total_ms"], listing["groups"]) == (
        3000,
        3000,
        0,
    )
    assert listing["again"] == 1


async def test_listing_holds_are_counted_per_part_only_when_that_part_waits(
    session, users, caplog, monkeypatch
) -> None:
    """A listing's pass counts analysis and measures holds separately under its owner,
    and an unchanged part contributes no hold even while a run is going."""
    listing, benchmark, _ = await _labelled(session)
    await _pass(session, listing, benchmark)
    original = dict(listing.source_digests)

    async def going(*_args: object) -> bool:
        """Keep the existing listing hold decision on its going-run branch."""
        return True

    monkeypatch.setattr(public_benchmarks, "run_going_on", going)
    observed = []
    for part in ("analysis", "measures", None):
        listing.source_digests = original | ({part: "0" * 64} if part else {})
        await session.flush()
        caplog.clear()
        with pass_timing.timed_pass(LISTING, benchmark.benchmark_id):
            await public_benchmarks.refresh_listing(session, listing)
        fields = _the_pass(caplog)
        assert (fields["kind"], fields["owner"]) == (
            LISTING,
            str(benchmark.benchmark_id),
        )
        observed.append(
            (fields["listing_hold_analysis"], fields["listing_hold_measures"])
        )
    assert observed == [(1, 0), (0, 1), (0, 0)]
