"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

import asyncio

import sqlalchemy as sa


# Review (Codex, Devin, Greptile, Custom Code Review #2319) invalid:
# PostgreSQL emits no lock-wait event; `_wait_locked` is the repo's 2 s bounded
# helper asserting `wait_event_type = 'Lock'` in `pg_stat_activity`, and
# `runtime_source` in `scripts/polling_guard/common.py` excludes `tests/`.
async def _wait_locked(observer, pid, pending):
    """Require an actual PostgreSQL lock wait rather than a scheduling delay."""
    for _ in range(200):
        waiting = await observer.scalar(
            sa.text(
                "SELECT wait_event_type FROM pg_stat_activity WHERE pid=:pid"
            ).bindparams(pid=pid)
        )
        if waiting == "Lock":
            return
        if pending.done():
            break
        await asyncio.sleep(0.01)
    raise AssertionError("competing transaction did not wait on a PostgreSQL lock")
