"""One billing pass in its own process, on its own CPU: the `ge-billing` Cloud Run job.
The worker's `usage-close` sweep closes the attempts this pass prices."""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial
from typing import Any, Final

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_core.adapters.billing_export import BillingExport
from ge_core.adapters.price_catalog import PriceCatalog
from ge_core.metering.usage import BILL_DAY
from ge_worker.billing_sync import Export, sync_billing, watermark
from ge_worker.cost_jumps import jump_report
from ge_worker.price_catalog import Catalog, sync_catalog_prices
from ge_worker.usage_allocate import allocate_usage

logger = logging.getLogger(__name__)

#: Postgres cancels a pass's statement that runs longer. On 2026-11-14 one statement
#: held both Cloud SQL cores for hours; after #1869 the slowest takes 0.6 to 3 s.
# Review note: no statement grows with a run of missed passes. The import writes one
# export day per transaction, Postgres times each executemany row alone, `allocate_day`
# reads one day, and the waiting-row reads scale with whole tables (0.06 to 3 s today).
STATEMENT_LIMIT: Final = timedelta(minutes=5)


def billing_sessions(
    limit: timedelta = STATEMENT_LIMIT,
) -> async_sessionmaker[AsyncSession]:
    """The process's sessions, every new connection given `statement_timeout` *limit*;
    call it before anything connects, since a connection already open keeps none."""
    from ge_api.db.session import get_engine, get_sessionmaker  # noqa: PLC0415

    sessions = get_sessionmaker()
    # Rounded up: Postgres reads `0ms` as no limit at all.
    setting = f"{math.ceil(limit / timedelta(milliseconds=1))}ms"
    # Review note: one listener per engine; only `_main` calls this, once per process,
    # and `dispose_engine` drops the engine with its listeners.
    # Review note: not asyncpg `server_settings` in `connect_args`: on Cloud SQL the
    # engine's `async_creator` is called with no arguments, so the setting never lands.
    event.listen(
        get_engine().sync_engine, "connect", partial(_limit_statements, setting)
    )
    return sessions


def _limit_statements(setting: str, dbapi_connection: Any, _record: Any) -> None:
    """Set `statement_timeout` outside any transaction, so no rollback undoes it; the
    server cancels by itself, since asyncpg's cancel cannot pass the Cloud SQL proxy."""
    dbapi_connection.run_async(
        lambda conn: conn.execute(
            "select set_config('statement_timeout', $1, false)", setting
        )
    )


async def run_pass(
    sessions: async_sessionmaker[AsyncSession],
    export: Export,
    *,
    now: datetime,
    catalog: Catalog | None = None,
) -> tuple[int, int]:
    """Sync Catalog prices (when configured), import the bill, then price the books."""
    # Review note (PR 3164): Google's Catalog API emits no price-change events (an
    # outside system, like the BigQuery bill export itself), so STA-66 piggybacks one
    # daily Catalog sync onto `ge-billing`'s existing scheduled pass while reducing that
    # schedule from every 6 hours to daily.
    if catalog is not None:
        try:
            synced = await sync_catalog_prices(
                sessions, catalog, today=now.astimezone(BILL_DAY).date()
            )
        except Exception:  # noqa: BLE001 -- catalog outage must not halt bill import
            logger.exception("catalog price sync failed; continuing with bill import")
        else:
            logger.info("catalog price sync wrote=%d", synced)
    imported = await sync_billing(sessions, export, now=now)
    allocated = await allocate_usage(sessions, now=now)
    return imported, allocated


async def run_and_report(
    sessions: async_sessionmaker[AsyncSession],
    export: Export,
    *,
    now: datetime,
    floor_usd: Decimal,
    multiple: Decimal,
    catalog: Catalog | None = None,
) -> tuple[int, int]:
    """One pass, then the WARNING line naming the bill lines its import made jump."""
    async with sessions() as session:
        held = await watermark(session)
    report = partial(
        _log_jumps,
        sessions,
        since=held,
        floor_micros=int(floor_usd * 1_000_000),
        multiple=multiple,
    )
    try:
        result = await run_pass(sessions, export, now=now, catalog=catalog)
    except BaseException:
        # Report after a failed pass too: its import has moved the watermark, so no
        # later pass would see these jumps as new. The pass's error is the one raised.
        try:
            await report()
        except Exception:
            logger.exception("cost jump report failed after a failed pass")
        raise
    await report()
    return result


async def _log_jumps(
    sessions: async_sessionmaker[AsyncSession],
    *,
    since: datetime | None,
    floor_micros: int,
    multiple: Decimal,
) -> None:
    """Log the line the `cost_line_jump` alert in alerting.tf matches, if any jumped."""
    jumped = await jump_report(
        sessions, since=since, floor_micros=floor_micros, multiple=multiple
    )
    if jumped:
        logger.warning(jumped)


async def _main() -> None:
    """Run one pass from the job's environment; a failure fails the execution."""
    from ge_api.db.session import dispose_engine  # noqa: PLC0415
    from ge_worker.schema_gate import (  # noqa: PLC0415
        assert_database_schema_current,
    )
    from ge_worker.settings import WorkerSettings  # noqa: PLC0415

    settings = WorkerSettings()
    table = settings.billing_export_table
    if not table:
        raise RuntimeError("GE_WORKER_BILLING_EXPORT_TABLE names no export table")
    sessions = billing_sessions()
    try:
        await assert_database_schema_current(sessions)
        project = table.split(".", 1)[0]
        export = BillingExport(project=project, table=table)
        catalog = PriceCatalog(quota_project=project)
        imported, allocated = await run_and_report(
            sessions,
            export,
            now=datetime.now(UTC),
            floor_usd=settings.cost_jump_floor_usd,
            multiple=settings.cost_jump_multiple,
            catalog=catalog,
        )
    finally:
        await dispose_engine()
    logger.info("billing pass imported=%d allocated=%d", imported, allocated)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(_main())
