"""Timing for laps and for an Analyze rebuild pass, which logs one line of its size and
the milliseconds of each phase and each kind of work, raised or not."""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Literal, get_args
from uuid import UUID

from ge_core.process_logging import info_line

_rebuild_line = info_line(f"{__name__}.rebuild")

#: The counts a pass's line logs after its owner, in order.
Count = Literal["again", "groups", "partitions", "held", "setups"]
#: The phases of a pass, in order, which with `other` sum to its total.
Phase = Literal["groups", "judge", "setups", "watched", "listing"]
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
    "setup_wait",
]
REBUILD_COUNTS, REBUILD_PHASES, REBUILD_STEPS = (
    get_args(Count),
    get_args(Phase),
    get_args(Step),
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


@dataclass
class PassTally:
    """What one rebuild pass has counted, readable even after it raised."""

    kind: str
    owner_id: UUID
    laps: dict[str, float] = field(default_factory=dict)
    counts: Counter[str] = field(default_factory=Counter)


#: The tally of the pass this task is running, absent outside one.
# Review finding shown invalid: a `run_beside` task copies this context, but the only
# task a pass starts is the rebuild starter, a workflow start that runs no lapped step.
PASS: ContextVar[PassTally | None] = ContextVar("rebuild_pass", default=None)


@contextmanager
def pass_lap(step: Phase | Step) -> Iterator[None]:
    """Add the time spent inside to the current pass's *step*; none outside a pass."""
    tally = PASS.get()
    if tally is None:
        yield
        return
    with lap(tally.laps, step, lambda: time.monotonic()):
        yield


def pass_count(name: Count) -> None:
    """Add one to the current pass's count *name*; nothing outside a pass."""
    tally = PASS.get()
    if tally is not None:
        tally.counts[name] += 1


@contextmanager
def timed_pass(kind: str, owner_id: UUID) -> Iterator[PassTally]:
    """Tally one rebuild pass of an owner for the length of the block and log its line
    in `finally`, so a pass that raises still logs what it counted."""
    tally = PassTally(kind, owner_id)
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
            + " ".join(f"{name}_ms=%d" for name in names),
            kind,
            owner_id,
            *(tally.counts[name] for name in REBUILD_COUNTS),
            *(shown[name] for name in names),
        )
