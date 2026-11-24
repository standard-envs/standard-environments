"""The worker's measure of comparisons a drain failed to measure or a retry decision
left owing: one ask per failure or settlement, each finished in its own commit."""

from __future__ import annotations

import asyncio
import logging

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import ComparisonAsk
from ge_api.services.ask_consumer import AskQueue, serve_asks
from ge_api.services.comparison_verdicts import measure_owed

logger = logging.getLogger(__name__)

#: The worker wake a new ask sends, on the channel every live change uses.
COMPARISON_SUBJECT = "queue:comparison-asks"


async def finish_ask(session: AsyncSession, ask_id: int) -> bool:
    """Lock one ask and measure its comparisons as the drain does, then delete it, or
    narrow it to those that failed; a second finisher waits, then skips it."""
    ask = await session.get(ComparisonAsk, ask_id, with_for_update=True)
    if ask is None:
        return True
    if failed := await measure_owed(session, ask.job_ids, ask.comparison_ids):
        # Narrow in place: the ask keeps its id and order, and an update sends no wake.
        ask.job_ids, ask.comparison_ids = [], failed
        return False
    await session.execute(
        sa.delete(ComparisonAsk).where(ComparisonAsk.ask_id == ask_id)
    )
    return True


async def drain_comparison_asks(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[bool, bool]:
    """Finish every ask present, each in its own commit. Returns whether any was found
    and whether any failed; a failed ask stays, narrowed, for the retry."""
    async with factory() as session:
        ask_ids = list(
            await session.scalars(
                sa.select(ComparisonAsk.ask_id).order_by(ComparisonAsk.ask_id)
            )
        )
    failed = False
    # An ask that keeps failing stays and rests the shared `serve_asks` backoff (at most
    # 30 s), as the sweep retried it every 5 min; a later ask can wait that long.
    for ask_id in ask_ids:
        try:
            async with factory() as session, session.begin():
                finished = await finish_ask(session, ask_id)
        except Exception:  # noqa: BLE001 -- one ask must not hold up the others
            logger.exception("comparison ask failed ask=%s", ask_id)
            failed = True
        else:
            failed |= not finished
    return bool(ask_ids), failed


async def _nothing_stale() -> None:
    """Write no asks at worker start, since every outstanding ask is already a row."""


async def comparison_asks(
    factory: async_sessionmaker[AsyncSession], stop: asyncio.Event
) -> None:
    """Serve each ask as it commits (`serve_asks`), with no gap between passes."""
    queue = AskQueue(
        "comparison ask",
        COMPARISON_SUBJECT,
        _nothing_stale,
        lambda: drain_comparison_asks(factory),
    )
    await serve_asks(queue, stop)
