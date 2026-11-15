"""The `ge-billing` job imports the bill, then prices it, in one pass of its own."""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_usage_allocate import JOB, T0, _attempt

from ge_api.db.session import dispose_engine
from ge_api.db.tables import ComputeBillLine, ComputeUsageAmount
from ge_api.settings import get_api_settings
from ge_core.adapters.billing_export import ExportLine
from ge_core.metering.usage import AmountKind
from ge_worker import billing_job
from ge_worker.billing_job import run_and_report, run_pass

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


ALERTS = Path(__file__).parents[3] / "infra/control-plane/dev/alerting.tf"


class _Bill:
    """Serves each held line in the window its export time falls in."""

    def __init__(self, *lines: ExportLine) -> None:
        """Hold *lines* for the passes that read them."""
        self.lines = lines

    async def pages(self, since: datetime, until: datetime) -> AsyncIterator[list]:
        """One page of the lines exported in (*since*, *until*]."""
        yield [line for line in self.lines if since < line.exported_at <= until]


def _bill() -> _Bill:
    """The attempt's line, then the same line a day later at 100 times the cost."""
    first = _line()
    later = replace(
        first,
        usage_date=first.usage_date + timedelta(days=1),
        cost_micros=126_000_000,
        exported_at=first.exported_at + timedelta(days=1),
    )
    return _Bill(first, later)


async def _report(sessions, caplog, **kw) -> list[str]:  # noqa: ANN001, ANN003
    """Import the first line, then run the pass that imports the jump; its warnings."""
    args = {"floor_usd": Decimal(1), "multiple": Decimal(3)} | kw
    await run_and_report(sessions, _bill(), now=NOW - timedelta(days=1), **args)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=billing_job.__name__):
        await run_and_report(sessions, _bill(), now=NOW, **args)
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


async def test_a_pass_warns_once_with_the_lines_that_jumped(sessions, caplog) -> None:
    """The line is a WARNING holding the phrase the cost alert's filter matches."""
    await _attempt(sessions, KEY, 60)

    (warning,) = await _report(sessions, caplog)

    phrase = re.search(r'textPayload:\\"([^"\\]+)\\"', ALERTS.read_text())
    assert phrase is not None
    assert warning.startswith(phrase.group(1) + "1: ")
    assert "$126.00 (7-day avg $0.18)" in warning


async def test_the_floor_setting_is_dollars(sessions, caplog) -> None:
    """A $126 day is under a $200 floor, so the pass stays quiet."""
    await _attempt(sessions, KEY, 60)

    assert await _report(sessions, caplog, floor_usd=Decimal(200)) == []


async def test_a_pass_whose_pricing_fails_still_names_its_jumps(
    sessions, caplog, monkeypatch
) -> None:
    """The import committed and moved the watermark, so no later pass would report."""
    await _attempt(sessions, KEY, 60)
    await run_and_report(
        sessions,
        _bill(),
        now=NOW - timedelta(days=1),
        floor_usd=Decimal(1),
        multiple=Decimal(3),
    )

    async def _fail(*_args, **_kw) -> int:  # noqa: ANN002, ANN003
        """Pricing fails after the import has committed."""
        raise RuntimeError("pricing failed")

    monkeypatch.setattr(billing_job, "allocate_usage", _fail)
    with (
        caplog.at_level(logging.WARNING, logger=billing_job.__name__),
        pytest.raises(RuntimeError, match="pricing failed"),
    ):
        await run_and_report(
            sessions, _bill(), now=NOW, floor_usd=Decimal(1), multiple=Decimal(3)
        )

    assert [r.getMessage() for r in caplog.records][-1].startswith("cost lines jumped")


async def test_a_failed_report_does_not_hide_why_the_pass_failed(
    sessions, monkeypatch
) -> None:
    """With the database gone both fail; the execution names the pass's own error."""

    async def _fail(*_args, **_kw) -> int:  # noqa: ANN002, ANN003
        """Pricing fails after the import has committed."""
        raise RuntimeError("pricing failed")

    async def _no_report(*_args, **_kw) -> str | None:  # noqa: ANN002, ANN003
        """The report's read fails too."""
        raise RuntimeError("report failed")

    monkeypatch.setattr(billing_job, "allocate_usage", _fail)
    monkeypatch.setattr(billing_job, "jump_report", _no_report)

    with pytest.raises(RuntimeError, match="pricing failed"):
        await run_and_report(
            sessions, _bill(), now=NOW, floor_usd=Decimal(1), multiple=Decimal(3)
        )


@pytest.fixture
async def job_database(isolated_engine, monkeypatch) -> AsyncIterator[None]:
    """The job's environment, its process engine on the isolated test database."""
    url = isolated_engine.url.render_as_string(hide_password=False)
    monkeypatch.setenv("GE_API_DATABASE_URL", url)
    monkeypatch.setenv("GE_API_CLOUD_SQL_INSTANCE", "")
    monkeypatch.setenv(
        "GE_WORKER_BILLING_EXPORT_TABLE",
        "ge-billing-dev.billing_export.gcp_billing_export_resource_v1_0A1B2C_3D4E5F_6A7B8C",
    )
    # Review note: the suite's autouse `_reset_settings_cache` clears this cache at each
    # test's setup and teardown, so no later test reads these settings.
    get_api_settings.cache_clear()
    await dispose_engine()
    try:
        yield
    finally:
        await dispose_engine()


async def test_the_job_gives_each_statement_five_minutes(
    job_database, monkeypatch
) -> None:
    """The execution's sessions carry the production limit, read back from Postgres."""
    seen: list[str] = []

    async def _probe(sessions, _export, **_kw) -> tuple[int, int]:  # noqa: ANN001, ANN003
        """Read the limit the pass's sessions run under, in place of the pass."""
        async with sessions() as session:
            seen.append(await session.scalar(sa.text("show statement_timeout")))
        return 0, 0

    monkeypatch.setattr(billing_job, "run_and_report", _probe)

    await billing_job._main()

    assert seen == ["5min"]


async def test_postgres_cancels_a_statement_past_the_limit(job_database) -> None:
    """A statement over the limit raises; the next one inside it completes."""
    sessions = billing_job.billing_sessions(timedelta(seconds=1))

    with pytest.raises(sa.exc.DBAPIError, match="statement timeout"):
        async with sessions() as session:
            await session.execute(sa.text("select pg_sleep(5)"))

    async with sessions() as session:
        await session.execute(sa.text("select pg_sleep(0.1)"))
        assert await session.scalar(sa.text("show statement_timeout")) == "1s"


async def test_a_limit_under_a_millisecond_still_limits(job_database) -> None:
    """Postgres reads `0ms` as no limit, so a sub-millisecond limit rounds up."""
    sessions = billing_job.billing_sessions(timedelta(microseconds=500))

    async with sessions() as session:
        assert await session.scalar(sa.text("show statement_timeout")) == "1ms"
