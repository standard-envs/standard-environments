"""Advisory-locked startup drift scan and per-item repair helper for projections."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Final

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

#: Each pass's drift-scan limit by lock name (incident 2026-12-04, STA-441: a scan ran
#: past 26 h at full CPU); times measured on ge-dev-pg 2026-12-05 at 99-100 % CPU.
SCAN_TIME_LIMITS_MS: Final[Mapping[str, int | None]] = {
    # 7.5 s measured; 8x that.
    "ge.canonical_task_counts.startup": 60_000,
    # 0.18 s measured; the canonical pass's limit.
    "ge.custom_member_counts.startup": 60_000,
    # No limit until STA-443: unfinished past 15 min, and a limit under its real time
    # would cancel it on every start and stop the startup chain after it for good.
    "ge.publication_ranking.startup": None,
    # 0.05 s measured; the canonical pass's limit.
    "ge.publication_current.startup": 60_000,
}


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
    limit_ms = SCAN_TIME_LIMITS_MS[lock_name]
    lock_key = sa.func.hashtext(lock_name)
    # Pin one connection through lock, scan, repairs, and unlock.
    async with bind.connect() as conn:
        acquired = bool(
            await conn.scalar(sa.select(sa.func.pg_try_advisory_lock(lock_key)))
        )
        if not acquired:
            await conn.rollback()
            return 0
        try:
            # Review (headless, 2026-12-05), not changed: a scan past its limit raises
            # like any failed start step and `project_queued` retries the chain, so a
            # regression shows, not skipped; a scan no measured limit fits gets None.
            if limit_ms is not None:
                # Local to the scan's transaction: the rollback below ends it, so no
                # pooled connection keeps it.
                await conn.execute(
                    sa.select(
                        sa.func.set_config("statement_timeout", f"{limit_ms}ms", True)
                    )
                )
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
