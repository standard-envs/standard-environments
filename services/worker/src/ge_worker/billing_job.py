"""One billing pass in its own process, on its own CPU: the `ge-billing` Cloud Run job.

The bill import and the usage split run one after the other here, never on the worker
that admits jobs. The worker's `usage-close` sweep closes the attempts this pass prices.

Run: `python -m ge_worker.billing_job`.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_core.adapters.billing_export import BillingExport
from ge_worker.billing_sync import Export, sync_billing
from ge_worker.usage_allocate import allocate_usage

logger = logging.getLogger(__name__)


async def run_pass(
    sessions: async_sessionmaker[AsyncSession], export: Export, *, now: datetime
) -> tuple[int, int]:
    """Import new export lines, then price and split the books; the rows each wrote."""
    imported = await sync_billing(sessions, export, now=now)
    allocated = await allocate_usage(sessions, now=now)
    return imported, allocated


async def _main() -> None:
    """Run one pass from the job's environment; a failure fails the execution."""
    from ge_api.db.session import dispose_engine, get_sessionmaker  # noqa: PLC0415
    from ge_worker.schema_gate import (  # noqa: PLC0415
        assert_database_schema_current,
    )
    from ge_worker.settings import WorkerSettings  # noqa: PLC0415

    table = WorkerSettings().billing_export_table
    if not table:
        raise RuntimeError("GE_WORKER_BILLING_EXPORT_TABLE names no export table")
    sessions = get_sessionmaker()
    try:
        await assert_database_schema_current(sessions)
        export = BillingExport(project=table.split(".", 1)[0], table=table)
        imported, allocated = await run_pass(sessions, export, now=datetime.now(UTC))
    finally:
        await dispose_engine()
    logger.info("billing pass imported=%d allocated=%d", imported, allocated)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(_main())
