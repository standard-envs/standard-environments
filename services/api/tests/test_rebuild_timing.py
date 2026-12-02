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
from analyze_board_public_support import _dataset, _group, _round
from leaderboard_model_lifetime_support import _setup
from run_ends_support import _slot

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




















async def _time_one_benchmark_pass(session, benchmark_id: UUID) -> None:
    """Time the owner activity once for assertions on an individual pass."""
    with pass_timing.timed_pass("benchmark", benchmark_id) as tally:
        result = await analyze_rebuild.rebuild_owner(
            worker_sessions(session), "benchmark", benchmark_id
        )
        tally.counts["again"] = int(result.again)










