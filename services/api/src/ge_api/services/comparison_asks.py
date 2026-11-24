"""The worker's measure of comparisons a drain failed to measure or a retry decision
left owing: one ask per failure or settlement, a comparison's asks finished as one."""

from __future__ import annotations

import asyncio
import logging

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.base import uuid_array
from ge_api.db.tables import ComparisonAsk
from ge_api.services.ask_consumer import AskQueue, serve_asks
from ge_api.services.comparison_verdicts import measure_owed

logger = logging.getLogger(__name__)

#: The worker wake a new ask sends, on the channel every live change uses.
COMPARISON_SUBJECT = "queue:comparison-asks"


async def finish_ask(session: AsyncSession, ask_id: int) -> bool:
    """Lock this ask and every ask naming one of its comparisons, in one statement in id
    order, and measure them once; all are deleted, or the first keeps the failures."""
    named = await session.scalar(
        sa.select(ComparisonAsk.comparison_ids).where(ComparisonAsk.ask_id == ask_id)
    )
    if named is None:
        return True
    # Review finding shown invalid (index `comparison_ids`): the table holds only
    # unfinished asks and a pass collapses them to one per comparison, so the scan
    # stays small; an index is a migration, and no measured delay asks for one.
    # Review note (PR 2761): an ask naming only jobs (written when the comparison lookup
    # failed) merges with no ask, so a direct ask for its comparison measures it again;
    # that is one more measure, and merging them would repeat the lookup that failed.
    asks = list(
        await session.scalars(
            sa.select(ComparisonAsk)
            .where(
                sa.or_(
                    ComparisonAsk.ask_id == ask_id,
                    ComparisonAsk.comparison_ids.op("&&")(uuid_array(named)),
                )
            )
            .order_by(ComparisonAsk.ask_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    if all(ask.ask_id != ask_id for ask in asks):
        return True
    # Review note (PR 2761): setup covers the whole union, rows then families as in
    # `lock_order.STAGES`; a setup failure keeps every ask, a later ask of the pass
    # naming the same comparison retries it at once, and none is lost.
    failed = await measure_owed(
        session,
        sorted({job for ask in asks for job in ask.job_ids}),
        sorted({comparison for ask in asks for comparison in ask.comparison_ids}),
    )
    if failed:
        # Narrow in place: the first ask keeps its id and order; no update wakes.
        first, *asks = asks
        first.job_ids, first.comparison_ids = [], failed
    if asks:
        ids = sa.literal([ask.ask_id for ask in asks], sa.ARRAY(sa.BigInteger))
        await session.execute(
            sa.delete(ComparisonAsk).where(ComparisonAsk.ask_id == sa.any_(ids))
        )
    return not failed


async def drain_comparison_asks(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[bool, bool]:
    """Finish every ask present, a comparison's asks together in one commit. Returns
    whether any was found and whether any failed; a failed ask stays, narrowed."""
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
