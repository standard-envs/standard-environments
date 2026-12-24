"""A rebuild pass logs one line of its size and the milliseconds of each phase and of
each kind of work in them, the only record of where a pass's seconds go."""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace
from typing import Any
from uuid import UUID

from ge_api.services import (
    benchmark_reader_totals,
    pass_timing,
)

#: The pass's one line, every field present.
REBUILD_LINE = re.compile(
    r"analyze rebuild kind=(\w+) owner=([0-9a-f-]{36}) again=(\d+) groups=(\d+)"
    r" partitions=(\d+) held=(\d+) setups=(\d+)"
    r" mark_score=\d+ mark_data=\d+ mark_definition=\d+"
    r" listing_hold_analysis=\d+ listing_hold_measures=\d+"
    r" reader_query_count=\d+ reader_query_rows=\d+ reader_whole=\d+"
    r" reader_families=\d+ reader_committed=\d+"
    r" groups_ms=\d+ recount_ms=\d+ judge_ms=\d+"
    r" setups_ms=\d+ listing_ms=\d+ rounds_ms=\d+ totals_ms=\d+ readers_ms=\d+"
    r" reader_pages_ms=\d+ other_ms=\d+"
    r" total_ms=\d+"
    r" lock_ms=\d+ leaderboard_ms=\d+ selection_ms=\d+ descriptive_ms=\d+"
    r" statistics_ms=\d+ sectors_ms=\d+ clean_ms=\d+ page_ms=\d+ parts_ms=\d+"
    r" inputs_ms=\d+ keys_ms=\d+ setup_wait_ms=\d+"
    r" reader_lock_ms=\d+ reader_query_ms=\d+ reader_writes_ms=\d+"
    r" reader_query_max_ms=\d+"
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


def test_the_reader_step_is_its_own_phase_of_the_line(caplog, monkeypatch) -> None:
    """A benchmark pass's reader debt and reader page steps log as `readers_ms` and
    `reader_pages_ms`, not in `other_ms`, and the phases still add up to `total_ms`."""
    now = _fake_clock(monkeypatch)
    caplog.clear()
    with pass_timing.timed_pass("benchmark", UUID(int=7)):
        with pass_timing.pass_lap("rounds"):
            now[0] += 1
        with pass_timing.pass_lap("readers"):
            now[0] += 3
        with pass_timing.pass_lap("reader_pages"):
            now[0] += 2
        now[0] += 0.5

    line = _the_pass(caplog)
    assert [
        line["rounds_ms"],
        line["readers_ms"],
        line["reader_pages_ms"],
        line["other_ms"],
    ] == [1000, 3000, 2000, 500]
    assert line["total_ms"] == 6500


async def test_reader_query_timing_counts_rows_and_slowest_query(monkeypatch, caplog):
    """Two queries keep their rows and report total and maximum elapsed time."""
    from test_benchmark_reader_totals import BENCHMARK, READER, F, G, _row

    now = [0.0]
    monkeypatch.setattr(pass_timing, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(benchmark_reader_totals, "reader_group_scope", lambda _: None)
    monkeypatch.setattr(benchmark_reader_totals, "scope_totals", lambda *args: [1, 2])
    rows = [[_row("org/f", 1, owner=READER)], [_row("org/g", 2, owner=READER)]]

    class Session:
        """Return two result sets after independently timed reads."""

        async def execute(self, statement):
            """Advance the clock for this query and return its rows."""
            now[0] += {1: 2.0, 2: 5.0}[statement]
            return SimpleNamespace(mappings=lambda: iter(rows[statement - 1]))

    with pass_timing.timed_pass("benchmark", BENCHMARK):
        session: Any = Session()
        result = await benchmark_reader_totals.reader_totals(session, BENCHMARK, {F, G})

    [line] = [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("analyze rebuild kind=")
    ]
    fields = dict(part.split("=", 1) for part in line.split()[2:])
    assert result == [rows[0][0], rows[1][0]]
    assert [
        fields[k]
        for k in (
            "reader_query_count",
            "reader_query_ms",
            "reader_query_max_ms",
            "reader_query_rows",
        )
    ] == ["2", "7000", "5000", "2"]
