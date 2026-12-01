"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

import asyncio

import sqlalchemy as sa

from ge_core.ports.identity import Principal, Role

ADMIN = Principal(user_id="operator", role=Role.ADMIN)


async def _waits_on_a_lock(
    observer, pending: asyncio.Task, *, backend: int | None = None
) -> None:
    """Require *pending* to wait in PostgreSQL on a lock, not to finish first; with
    *backend*, its session's `pg_backend_pid()`, no other session's wait counts."""
    for _ in range(500):
        if pending.done():
            break
        waiting = await observer.scalar(
            sa.text(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                " AND pid = coalesce(:backend, pid)"
            ).bindparams(sa.bindparam("backend", backend, sa.Integer))
        )
        # A new transaction reads a fresh activity snapshot.
        await observer.rollback()
        if waiting:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the request did not wait on a PostgreSQL lock")
