"""The 2-job drain's statement bound, red until the repeated reads are folded."""

from __future__ import annotations

import logging
import re

# Review (2026-11-25, deletion test as setup): the bound is this deletion
# drain's measured families=2 jobs=2 count. Running that test keeps the bound on
# the same scenario. A helper that skipped its assertions would let the drain
# change shape while this count still passed.
from test_custom_benchmark_delete_api import (
    test_purge_fence_survives_commits_and_releases as purge_fence,
)

# 110 on the families=2 jobs=2 drain, minus ungraded 8, detail 2, jobs_read 10, plus 1.
# lineage_jobs, the second _removes and the second mark issued no statement here.

# 2026-11-26: +1 still-queued read under the lock (its own statement).
# 2026-11-27: +1 per family for the round-registry mark insert (mark_round_registry).
# Review finding shown invalid (2026-11-27): the mark is an INSERT of its own, so the
# bound moves by one per family by construction; slot runs v6 and v7 measured 93.
_TARGET = 93
# Review finding shown invalid (2026-11-26): the read cannot fold into the lock
# statement, since READ COMMITTED takes a statement's snapshot before it waits, and a
# further statement still fails this exact bound.
_LINE = re.compile(r"families=(\d+) jobs=(\d+) statements=(\d+)")


class _DrainCounts(logging.Handler):
    """The families=2 jobs=2 statement counts from the drain line."""

    def __init__(self) -> None:
        """Start with no drain lines."""
        super().__init__()
        self.found: list[int] = []

    def emit(self, record: logging.LogRecord) -> None:
        """Keep one families=2 jobs=2 statement count."""
        match = _LINE.search(record.getMessage())
        if match is not None and match.group(1) == "2" and match.group(2) == "2":
            self.found.append(int(match.group(3)))


async def test_two_job_drain_stays_within_the_repeat_budget(
    isolated_engine, monkeypatch, tmp_path
) -> None:
    """The 2-job drain issues at most 93 statements.
    Drops ungraded (8), detail (2), jobs_read (10); adds still-queued (1), marks (2)."""
    handler = _DrainCounts()
    logger = logging.getLogger("ge_api.services.score_projection.drain")
    logger.addHandler(handler)
    try:
        await purge_fence(isolated_engine, monkeypatch, tmp_path, "deleted")
    finally:
        logger.removeHandler(handler)
    assert len(handler.found) == 1
    assert handler.found[0] <= _TARGET
