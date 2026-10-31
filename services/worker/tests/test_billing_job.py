"""The `ge-billing` job imports the bill, then prices it, in one pass of its own."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_usage_allocate import JOB, T0, _attempt

from ge_api.db.tables import ComputeBillLine, ComputeUsageAmount
from ge_core.adapters.billing_export import ExportLine
from ge_core.metering.usage import AmountKind
from ge_worker.billing_job import run_pass

NOW = datetime(2026, 8, 3, 12, tzinfo=UTC)
KEY = f"ge-{JOB}-agent"


def _line() -> ExportLine:
    """An N2 core line for the attempt's Batch job, as the export writes it."""
    return ExportLine(
        usage_date=T0.date(),
        invoice_month=T0.strftime("%Y-%m"),
        service="Compute Engine",
        sku="N2 Instance Core running in Americas",
        sku_id="BB77-5FDA-69D9",
        region="us-east1",
        resource_name="ge-c50ca9ba-6026-4-cbb7d845-group0-0-3xkr",
        batch_job_id=KEY,
        ge_job_id=JOB,
        ge_phase="agent",
        usage_unit="hour",
        usage_amount=Decimal(4),
        cost_micros=1_260_000,
        credits_micros=0,
        exported_at=max(T0, datetime(2026, 8, 1, 6, tzinfo=UTC)),
    )


class _Export:
    """Serves one line once, or raises when given an error."""

    def __init__(self, line: ExportLine | None = None, error: Exception | None = None):
        """Hold the *line* to serve, or the *error* to raise on a read."""
        self.line, self.error = line, error

    async def pages(self, since: datetime, until: datetime) -> AsyncIterator[list]:
        """The held line when its export time falls in (*since*, *until*]."""
        if self.error is not None:
            raise self.error
        yield [
            line
            for line in ([self.line] if self.line else [])
            if since < line.exported_at <= until
        ]


@pytest.fixture
def sessions(isolated_engine):
    """Sessions on the isolated test database."""
    return async_sessionmaker(isolated_engine, expire_on_commit=False)


async def test_a_pass_prices_the_lines_it_imported(sessions) -> None:
    """The split runs after the import, so one pass bills a line it just read."""
    attempt = await _attempt(sessions, KEY, 60)

    imported, allocated = await run_pass(sessions, _Export(_line()), now=NOW)

    assert imported == 1
    assert allocated > 0
    async with sessions() as read:
        billed = list(
            await read.scalars(
                sa.select(ComputeUsageAmount).where(
                    ComputeUsageAmount.attempt_id == attempt,
                    ComputeUsageAmount.kind == AmountKind.BILLED,
                )
            )
        )
    assert [amount.cents for amount in billed] == [126]


async def test_a_failed_import_stops_the_pass(sessions) -> None:
    """A read failure fails the execution, and prices nothing from a partial bill."""
    await _attempt(sessions, KEY, 60)

    with pytest.raises(RuntimeError, match="export unavailable"):
        await run_pass(
            sessions, _Export(error=RuntimeError("export unavailable")), now=NOW
        )

    async with sessions() as read:
        assert await read.scalar(sa.select(sa.func.count(ComputeBillLine.line_id))) == 0
        assert (
            await read.scalar(sa.select(sa.func.count(ComputeUsageAmount.amount_id)))
            == 0
        )
