"""The billing sync imports export windows into the books, once, with prices learned."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import ComputeBillLine, ComputeMonthClose, ComputePrice
from ge_core.adapters.billing_export import BillingExport, ExportLine
from ge_core.metering.cost_classes import CostClass
from ge_worker.billing_sync import BILLING_START, line_key, sync_billing

RECORDED = Path(__file__).parents[3] / "packages/ge-core/tests/fixtures/billing_export"
NOW = datetime(2026, 8, 3, 12, tzinfo=UTC)


def _line(**kw) -> ExportLine:  # noqa: ANN003
    """An N2 core line for one Batch agent attempt, exported on 2026-08-01."""
    fields = {
        "usage_date": date(2026, 8, 1),
        "invoice_month": "2026-08",
        "service": "Compute Engine",
        "sku": "N2 Instance Core running in Americas",
        "sku_id": "BB77-5FDA-69D9",
        "region": "us-east1",
        "resource_name": "ge-c50ca9ba-6026-4-cbb7d845-group0-0-3xkr",
        "batch_job_id": "ge-c50ca9ba-6026-41cb-9d33-11a235d6316e-agent",
        "ge_job_id": "c50ca9ba-6026-41cb-9d33-11a235d6316e",
        "ge_phase": "agent",
        "usage_unit": "hour",
        "usage_amount": Decimal(4),
        "cost_micros": 126_444,
        "credits_micros": 0,
        "exported_at": datetime(2026, 8, 1, 6, tzinfo=UTC),
    } | kw
    return ExportLine(**fields)


class _Export:
    """Serves each held line in the window its export time falls in."""

    def __init__(self, *lines: ExportLine) -> None:
        """Hold *lines*; `windows` keeps every window read."""
        self.lines = list(lines)
        self.windows: list[tuple[datetime, datetime]] = []

    async def pages(
        self, since: datetime, until: datetime
    ) -> AsyncIterator[list[ExportLine]]:
        """One page of the lines exported in (*since*, *until*]."""
        self.windows.append((since, until))
        yield [line for line in self.lines if since < line.exported_at <= until]


@pytest.fixture
def sessions(isolated_engine):
    """Sessions on the isolated test database."""
    return async_sessionmaker(isolated_engine, expire_on_commit=False)


async def _lines(sessions) -> list[ComputeBillLine]:  # noqa: ANN001
    """Every imported line, oldest export first."""
    async with sessions() as session:
        return list(
            await session.scalars(
                sa.select(ComputeBillLine).order_by(ComputeBillLine.exported_at)
            )
        )


class _Recorded:
    """Answers BigQuery calls with the two pages recorded live on 2026-10-18."""

    def __init__(self) -> None:
        """Serve the first page, then the last."""
        self.bodies = [
            json.loads((RECORDED / f"{name}.json").read_text())["body"]
            for name in ("query-first-page", "query-last-page")
        ]

    def request(self, *_args, **_kwargs):  # noqa: ANN002, ANN003, ANN201
        """The next recorded page as a response."""
        body = self.bodies.pop(0)
        return SimpleNamespace(status_code=200, content=b"{}", json=lambda: body)


async def test_the_recorded_window_imports_with_its_keys_and_micros(sessions) -> None:
    """The live pages land as lines, labels and micro-dollars intact."""
    export = BillingExport(project="p", table="p.billing_export.t", session=_Recorded())
    pages = [line async for page in export.pages(BILLING_START, NOW) for line in page]
    when = BILLING_START.replace(hour=1)
    replay = _Export(*(replace(line, exported_at=when) for line in pages))

    written = await sync_billing(sessions, replay, now=NOW)

    lines = await _lines(sessions)
    assert written == len(lines) == len(pages) == 80
    labelled = [line for line in lines if line.batch_job_id]
    assert labelled and all(line.ge_job_id for line in labelled)
    assert sum(line.cost_micros for line in lines) == sum(p.cost_micros for p in pages)


async def test_lines_are_classified_by_the_cost_class_rows(sessions) -> None:
    """Job-labelled compute is run compute, a reservation is platform, the main VM is
    always-on."""
    export = _Export(
        _line(),
        _line(
            resource_name="ge-n2-standard-4-us-east1-b-res",
            batch_job_id=None,
            ge_job_id=None,
            ge_phase=None,
        ),
        _line(
            resource_name="ge-dev-main",
            batch_job_id=None,
            ge_job_id=None,
            ge_phase=None,
        ),
    )

    await sync_billing(sessions, export, now=NOW)

    classes = {line.resource_name: line.cost_class for line in await _lines(sessions)}
    assert classes == {
        "ge-c50ca9ba-6026-4-cbb7d845-group0-0-3xkr": CostClass.RUN_COMPUTE,
        "ge-n2-standard-4-us-east1-b-res": CostClass.PLATFORM,
        "ge-dev-main": CostClass.ALWAYS_ON,
    }


async def test_a_second_sync_reads_only_after_the_watermark(sessions) -> None:
    """Rerunning adds nothing; the rerun starts at the newest imported export time."""
    export = _Export(_line())
    await sync_billing(sessions, export, now=NOW)
    export.windows.clear()

    assert await sync_billing(sessions, export, now=NOW) == 0

    assert len(await _lines(sessions)) == 1
    assert export.windows[0][0] == datetime(2026, 8, 1, 6, tzinfo=UTC)


async def test_a_later_line_for_a_held_key_is_a_restatement(sessions) -> None:
    """KTD12: a key's next export rows append a delta line marked as a restatement."""
    first = _line()
    later = _line(cost_micros=-20_000, exported_at=datetime(2026, 8, 2, 9, tzinfo=UTC))
    await sync_billing(sessions, _Export(first, later), now=NOW)

    held, delta = await _lines(sessions)
    assert held.line_key == delta.line_key == line_key(first)
    assert (held.is_restatement, delta.is_restatement) == (False, True)
    assert held.cost_micros + delta.cost_micros == 106_444


async def test_a_delta_for_a_closed_month_books_into_the_next_open_one(
    sessions,
) -> None:
    """A restatement of a closed August lands in September's books."""
    async with sessions() as session, session.begin():
        session.add(
            ComputeMonthClose(
                invoice_month="2026-08",
                closed_by="owner",
                user_micros=0,
                platform_micros=0,
                always_on_micros=0,
                unattributed_micros=0,
                credits_micros=0,
                carried_in_micros=0,
                rounding_residual_micros=0,
                invoice_micros=0,
                invoice_credits_micros=0,
                difference_micros=0,
                difference_credits_micros=0,
                latest_usage_date=date(2026, 8, 31),
            )
        )

    await sync_billing(sessions, _Export(_line()), now=NOW)

    (line,) = await _lines(sessions)
    assert (line.invoice_month, line.booked_month) == ("2026-08", "2026-09")


async def test_a_moved_price_adds_a_row_and_an_unchanged_one_does_not(sessions) -> None:
    """KTD6: the first window learns $0.03161/h; the same price again adds nothing, a
    new one adds a dated row."""
    day2 = datetime(2026, 8, 2, 6, tzinfo=UTC)
    export = _Export(
        _line(),
        _line(usage_date=date(2026, 8, 2), exported_at=day2, resource_name="vm-2"),
        _line(
            usage_date=date(2026, 8, 3),
            exported_at=datetime(2026, 8, 3, 6, tzinfo=UTC),
            resource_name="vm-3",
            cost_micros=140_000,
        ),
    )

    await sync_billing(sessions, export, now=NOW)

    async with sessions() as session:
        prices = list(
            await session.scalars(
                sa.select(ComputePrice).order_by(ComputePrice.effective_from)
            )
        )
    assert [(p.unit_price, p.effective_from) for p in prices] == [
        (Decimal("0.03161"), date(2026, 8, 1)),
        (Decimal("0.03500"), date(2026, 8, 3)),
    ]


async def test_one_window_learns_each_usage_dates_own_price(sessions) -> None:
    """PR 1049 review: two usage dates in one export window, either side of a price
    move, each learn their own dated row instead of one blended price."""
    window = datetime(2026, 8, 2, 6, tzinfo=UTC)
    export = _Export(
        _line(exported_at=window),
        _line(
            usage_date=date(2026, 8, 2),
            exported_at=window,
            resource_name="vm-2",
            cost_micros=140_000,
        ),
    )

    await sync_billing(sessions, export, now=NOW)

    async with sessions() as session:
        prices = list(
            await session.scalars(
                sa.select(ComputePrice).order_by(ComputePrice.effective_from)
            )
        )
    assert [(p.unit_price, p.effective_from) for p in prices] == [
        (Decimal("0.03161"), date(2026, 8, 1)),
        (Decimal("0.03500"), date(2026, 8, 2)),
    ]


async def test_a_late_price_compares_with_the_row_in_force_on_its_date(
    sessions,
) -> None:
    """PR 1049 review: a late 3 Aug line at the 5 Aug price still dates that price
    from 3 Aug, since 1 Aug's price was the one in force then."""
    export = _Export(
        _line(),
        _line(
            usage_date=date(2026, 8, 5),
            exported_at=datetime(2026, 8, 5, 6, tzinfo=UTC),
            resource_name="vm-5",
            cost_micros=140_000,
        ),
        _line(
            usage_date=date(2026, 8, 3),
            exported_at=datetime(2026, 8, 6, 6, tzinfo=UTC),
            resource_name="vm-3",
            cost_micros=140_000,
        ),
    )

    await sync_billing(sessions, export, now=datetime(2026, 8, 7, 12, tzinfo=UTC))

    async with sessions() as session:
        prices = list(
            await session.scalars(
                sa.select(ComputePrice).order_by(ComputePrice.effective_from)
            )
        )
    assert [(p.unit_price, p.effective_from) for p in prices] == [
        (Decimal("0.03161"), date(2026, 8, 1)),
        (Decimal("0.03500"), date(2026, 8, 3)),
        (Decimal("0.03500"), date(2026, 8, 5)),
    ]


async def test_a_window_writes_its_lines_in_batches(sessions, isolated_engine) -> None:
    """One bulk insert a window: 500 lines cost no 500 round trips."""
    inserts: list[str] = []

    def record(conn, cursor, statement, *_) -> None:  # noqa: ANN001, ANN002
        """Keep each insert into the bill lines."""
        if statement.startswith("INSERT INTO compute_bill_lines"):
            inserts.append(statement)

    # As production writes them: labelled and unlabelled lines interleaved by key.
    lines = [
        _line(
            resource_name=f"ge-c50ca9ba-group0-{i}",
            **({} if i % 2 else {"batch_job_id": None, "ge_job_id": None}),
        )
        for i in range(500)
    ]
    sa.event.listen(isolated_engine.sync_engine, "before_cursor_execute", record)
    try:
        assert await sync_billing(sessions, _Export(*lines), now=NOW) == 500
    finally:
        sa.event.remove(isolated_engine.sync_engine, "before_cursor_execute", record)

    assert len(await _lines(sessions)) == 500
    assert 0 < len(inserts) < 10


async def test_a_window_past_the_drivers_parameter_limit_still_imports(
    sessions,
) -> None:
    """PR 1053 review: asyncpg binds at most 32,767 parameters per query, so a day with
    more bill lines than that checks the keys it already holds in batches."""
    from ge_worker.billing_sync import import_window

    count = 32_800
    lines = [_line(resource_name=f"ge-vm-{n}") for n in range(count)]
    async with sessions() as session, session.begin():
        assert await import_window(session, lines) == count
