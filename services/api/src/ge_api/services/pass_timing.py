"""Timing for laps, for an Analyze rebuild pass, which logs one line of its size and the
milliseconds of each phase and kind of work, and for a timed housekeeping row's run."""

from __future__ import annotations

import logging
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Literal, get_args
from uuid import UUID

from ge_core.process_logging import info_line

_rebuild_line = info_line(f"{__name__}.rebuild")

#: The counts a pass's line logs after its owner, in order.
Count = Literal[
    "again",
    "groups",
    "partitions",
    "held",
    "setups",
    "mark_score",
    "mark_data",
    "mark_definition",
    "listing_hold_analysis",
    "listing_hold_measures",
    "reader_query_count",
    "reader_query_rows",
    "reader_whole",
    "reader_families",
    "reader_committed",
]
#: Mark classes in the snapshots a pass already reads, independent of ask causes.
MARK_COUNTS: dict[str, Count] = {
    "score": "mark_score",
    "data": "mark_data",
    "definition": "mark_definition",
}
#: The phases of a pass, in order, which with `other` sum to its total.
Phase = Literal[
    "groups",
    "recount",
    "judge",
    "setups",
    "listing",
    "rounds",
    "totals",
    "readers",
    "reader_pages",
]
#: The kinds of work inside the phases, summed across standard groups and setups.
Step = Literal[
    "lock",
    "leaderboard",
    "selection",
    "descriptive",
    "statistics",
    "sectors",
    "clean",
    "page",
    "parts",
    "inputs",
    "keys",
    "setup_wait",
    "reader_lock",
    "reader_query",
    "reader_writes",
]
REBUILD_COUNTS, REBUILD_PHASES, REBUILD_STEPS = (
    get_args(Count),
    get_args(Phase),
    get_args(Step),
)

#: The batch sweep's counts, then its steps, as its housekeeping line logs them.
SweepCount = Literal["held", "woken"]
SweepStep = Literal["revoked", "exited", "deleted", "held", "wake"]
#: Local recovery's counts: the sweep's, with the deleted rows it woke.
RecoveryCount = Literal["held", "deleted", "woken"]
#: The round registry's counts and steps, in its line's order.
RoundCount = Literal["datasets", "rounds"]
RoundStep = Literal["datasets", "lock", "rounds", "stored", "apply", "flush", "commit"]
#: The remote-lane reconcile's counts and steps, in its line's order.
LaneCount = Literal["lanes", "active", "known", "live", "listed", "due", "usage_closed"]
LaneStep = Literal[
    "publish",
    "lane_rows",
    "lane_reconcile",
    "batch_rows",
    "batch_list",
    "batch_marks",
    "cloud_run",
    "refinements",
]
#: Every label a tally counts, and every label it laps.
Counted = Count | SweepCount | RecoveryCount | RoundCount | LaneCount
Lapped = Phase | Step | SweepStep | RoundStep | LaneStep
#: The housekeeping methods whose line adds fields after `result=`: counts, then steps.
# Review finding shown invalid: renaming a timed row fails its test, which calls
# `housekeeping` by the method name and fullmatches the line's fields.
ROW_FIELDS: dict[str, tuple[tuple[Counted, ...], tuple[Lapped, ...]]] = {
    "recover_local": (get_args(RecoveryCount), get_args(SweepStep)),
    "sweep_batch_status": (get_args(SweepCount), get_args(SweepStep)),
    "register_completed_rounds": (get_args(RoundCount), get_args(RoundStep)),
    "reconcile_remote_lanes": (
        (*get_args(RecoveryCount), *get_args(LaneCount)),
        (*get_args(SweepStep), *get_args(LaneStep)),
    ),
}


@contextmanager
def startup_pass(line: logging.Logger, name: str) -> Iterator[None]:
    """Log elapsed wall time once a startup pass completes."""
    started = time.monotonic()
    yield
    line.info(
        "startup pass done pass=%s seconds=%.3f", name, time.monotonic() - started
    )


@contextmanager
def lap(
    laps: dict[str, float], step: str, clock: Callable[[], float]
) -> Iterator[None]:
    """Add the time *clock* reads inside to *laps[step]*, raised or not."""
    # Review finding shown invalid: the clock argument keeps the score drain on its own
    # clock (its timing tests patch `score_projection.time`), which one module-level
    # clock would not follow.
    start = clock()
    try:
        yield
    finally:
        laps[step] = laps.get(step, 0.0) + clock() - start


DrainBoardStep = Literal["owner_lock", "holdings", "mark_select", "mark_write"]
DRAIN_BOARD_STEPS = get_args(DrainBoardStep)


@dataclass
class DrainBoardTiming:
    """Board work performed inside one score drain."""

    clock: Callable[[], float]
    laps: dict[str, float] = field(default_factory=dict)
    owners: set[tuple[str, UUID]] = field(default_factory=set)
    setup_rows: int = 0


DRAIN_BOARD_TIMING: ContextVar[DrainBoardTiming | None] = ContextVar(
    "drain_board_timing", default=None
)


def drain_board_lap(step: DrainBoardStep) -> AbstractContextManager[None]:
    """Time this part of board marking when it runs inside a score drain."""
    timing = DRAIN_BOARD_TIMING.get()
    return nullcontext() if timing is None else lap(timing.laps, step, timing.clock)


@dataclass
class PassTally:
    """What one rebuild pass or timed housekeeping run has counted, readable even after
    it raised."""

    laps: dict[str, float] = field(default_factory=dict)
    counts: Counter[Counted] = field(default_factory=Counter)
    reader_query_max: float = 0.0


#: The tally of the pass or timed housekeeping run this task is in, absent outside one.
# Review finding shown invalid: a task a pass or timed run starts copies this context,
# but none laps or counts. A pass's one `run_beside` task is the rebuild starter, a
# workflow start, and a timed run's `_fan_out` tasks only signal, counted after them.
PASS: ContextVar[PassTally | None] = ContextVar("pass_tally", default=None)


@contextmanager
def pass_lap(step: Lapped) -> Iterator[None]:
    """Add the time spent inside to the current tally's *step*; none outside a tally."""
    tally = PASS.get()
    if tally is None:
        yield
        return
    before = tally.laps.get(step, 0.0)
    try:
        with lap(tally.laps, step, lambda: time.monotonic()):
            yield
    finally:
        if step == "reader_query":
            tally.reader_query_max = max(
                tally.reader_query_max, tally.laps[step] - before
            )


def pass_count(name: Counted, n: int = 1) -> None:
    """Add *n* to the current tally's count *name*; nothing outside a tally."""
    tally = PASS.get()
    if tally is not None:
        tally.counts[name] += n


def pass_marks(marks: Mapping[UUID, tuple[str, str]]) -> None:
    """Count each board's mark class in an existing pre-build snapshot, once."""
    for _digest, why in marks.values():
        if name := MARK_COUNTS.get(why):
            pass_count(name)


@contextmanager
def timed_row(method: str) -> Iterator[Callable[[], str]]:
    """Tally a run of housekeeping *method* in the block; yield a call that returns the
    ` name=value` fields its line adds after `result=`, empty for an untimed method."""
    fields = ROW_FIELDS.get(method)
    if fields is None:
        # Review finding shown invalid: the `row=demo` tests in `test_schedules.py`
        # fullmatch an untimed row's line, so any suffix here fails them.
        yield lambda: ""
        return
    counts, steps = fields
    tally = PassTally()
    token = PASS.set(tally)

    def shown() -> str:
        """The counts, then each step's milliseconds, as counted so far."""
        values: list[tuple[str, int]] = [(name, tally.counts[name]) for name in counts]
        values += [(f"{s}_ms", round(tally.laps.get(s, 0.0) * 1000)) for s in steps]
        return "".join(f" {name}={value}" for name, value in values)

    try:
        yield shown
    finally:
        PASS.reset(token)


@contextmanager
def timed_pass(kind: str, owner_id: UUID) -> Iterator[PassTally]:
    """Tally one rebuild pass of an owner for the length of the block and log its line
    in `finally`, so a pass that raises still logs what it counted."""
    tally = PassTally()
    token = PASS.set(tally)
    started = time.monotonic()
    try:
        yield tally
    finally:
        PASS.reset(token)
        total = time.monotonic() - started
        laps = dict(tally.laps)
        laps["other"] = total - sum(laps.get(p, 0.0) for p in REBUILD_PHASES)
        names = (*REBUILD_PHASES, "other", "total", *REBUILD_STEPS)
        shown = {name: round(laps.get(name, 0.0) * 1000) for name in names}
        # Rounded alone the phases and the total can differ by a millisecond or two.
        shown["total"] = sum(shown[name] for name in (*REBUILD_PHASES, "other"))
        _rebuild_line.info(
            "analyze rebuild kind=%s owner=%s "
            + " ".join(f"{name}=%d" for name in REBUILD_COUNTS)
            + " "
            + " ".join(f"{name}_ms=%d" for name in names)
            + " reader_query_max_ms=%d",
            kind,
            owner_id,
            *(tally.counts[name] for name in REBUILD_COUNTS),
            *(shown[name] for name in names),
            round(tally.reader_query_max * 1000),
        )
