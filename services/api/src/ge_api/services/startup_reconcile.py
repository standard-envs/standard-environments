"""Advisory-locked startup drift scan and per-item repair helper for projections."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.services.pass_timing import startup_pass
from ge_core.process_logging import info_line

_startup_line = info_line(f"{__name__}.startup")


async def run_startup_reconcile_pass[T](
    sessions: async_sessionmaker[AsyncSession],
    *,
    caller: str,
    lock_name: str,
    drift_stmt: sa.Select[tuple[T]],
    repair: Callable[[AsyncSession, T], Awaitable[int]],
) -> int:
    """Run one advisory-locked startup drift scan and per-item repair pass."""
    bind = sessions.kw.get("bind")
    if bind is None:
        raise RuntimeError(f"{caller} requires a bound sessionmaker")
    lock_key = sa.func.hashtext(lock_name)
    # Pin one connection through lock, scan, repairs, and unlock.
    async with bind.connect() as conn:
        acquired = bool(
            await conn.scalar(sa.select(sa.func.pg_try_advisory_lock(lock_key)))
        )
        if not acquired:
            await conn.rollback()
            _startup_line.info("startup pass skipped pass=%s", lock_name)
            return 0
        with startup_pass(_startup_line, lock_name):
            try:
                drifted = list((await conn.scalars(drift_stmt)).all())
                # End the read tx while keeping `conn` checked out for the unlock.
                await conn.rollback()
                updated = 0
                for item in drifted:
                    async with sessions(bind=conn) as session:
                        updated += await repair(session, item)
                        await session.commit()
                return updated
            finally:
                # Clear any aborted transaction state before releasing the session lock.
                await conn.rollback()
                await conn.execute(sa.select(sa.func.pg_advisory_unlock(lock_key)))
                await conn.commit()
