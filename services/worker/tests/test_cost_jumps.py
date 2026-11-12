"""A billing pass names the bill lines that jumped in it, once each."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_core.adapters.billing_export import ExportLine
from ge_worker.billing_sync import sync_billing, watermark
from ge_worker.cost_jumps import CostJump, cost_jumps, jump_report

DAY = date(2026, 11, 10)
EGRESS = "Artifact Registry Network Inter Region Egress North America to North America"
FLOOR = 1_000_000
MULTIPLE = Decimal(3)


def _line(day: date, micros: int, *, exported: datetime, **kw) -> ExportLine:  # noqa: ANN003
    """One registry egress line for *day*, as the export writes it."""
    fields = {
        "usage_date": day,
        "invoice_month": day.strftime("%Y-%m"),
        "service": "Artifact Registry",
        "sku": EGRESS,
        "sku_id": "E0F1-5B5B-4B8A",
        "region": "us-east1",
        "resource_name": None,
        "batch_job_id": None,
        "ge_job_id": None,
        "ge_phase": None,
        "usage_unit": "gibibyte",
        "usage_amount": Decimal(micros) / 10_000,
        "cost_micros": micros,
        "credits_micros": 0,
        "exported_at": exported,
    } | kw
    return ExportLine(**fields)


class _Export:
    """Serves each held line in the window its export time falls in."""

    def __init__(self, *lines: ExportLine) -> None:
        """Hold *lines* for the passes that read them."""
        self.lines = list(lines)

    async def pages(
        self, since: datetime, until: datetime
    ) -> AsyncIterator[list[ExportLine]]:
        """One page of the lines exported in (*since*, *until*]."""
        yield [line for line in self.lines if since < line.exported_at <= until]


def _noon(day: date) -> datetime:
    """Noon UTC on the day after *day*, when its usage has been exported."""
    return datetime(day.year, day.month, day.day, 12, tzinfo=UTC) + timedelta(days=1)


def _week(micros: int) -> list[ExportLine]:
    """The seven days before `DAY` at *micros* each, exported the day after each."""
    return [
        _line(DAY - timedelta(days=back), micros, exported=_noon(DAY - timedelta(back)))
        for back in range(1, 8)
    ]


@pytest.fixture
def sessions(isolated_engine):
    """Sessions on the isolated test database."""
    return async_sessionmaker(isolated_engine, expire_on_commit=False)


async def _pass(sessions, export: _Export, now: datetime) -> list[CostJump]:  # noqa: ANN001
    """One billing pass at *now*; the jumps it made true."""
    async with sessions() as session:
        since = await watermark(session)
    await sync_billing(sessions, export, now=now)
    return await cost_jumps(
        sessions, since=since, floor_micros=FLOOR, multiple=MULTIPLE
    )


async def test_a_line_new_on_the_bill_is_a_jump(sessions) -> None:
    """Registry egress at nothing for a week, then $6.78 in a day, as on 2026-11-10."""
    history = [
        _line(day, 5_000_000, exported=_noon(day), service="Cloud SQL", sku="vCPU")
        for day in (DAY - timedelta(days=back) for back in range(1, 8))
    ]
    export = _Export(*history, _line(DAY, 6_780_000, exported=_noon(DAY)))
    assert await _pass(sessions, export, _noon(DAY - timedelta(days=1))) == []

    jumps = await _pass(sessions, export, _noon(DAY) + timedelta(hours=2))

    assert jumps == [CostJump(DAY, "Artifact Registry", EGRESS, 6_780_000, 0)]


async def test_a_line_near_its_own_average_is_not_a_jump(sessions) -> None:
    """$5 a day, then $6: more, and nowhere near three times."""
    export = _Export(*_week(5_000_000), _line(DAY, 6_000_000, exported=_noon(DAY)))
    await _pass(sessions, export, _noon(DAY - timedelta(days=1)))

    assert await _pass(sessions, export, _noon(DAY) + timedelta(hours=2)) == []


async def test_a_line_three_times_its_average_is_a_jump(sessions) -> None:
    """NAT at $5.76 a day, then $23.86, as on 2026-11-06; the average is reported."""
    export = _Export(*_week(5_760_000), _line(DAY, 23_860_000, exported=_noon(DAY)))
    await _pass(sessions, export, _noon(DAY - timedelta(days=1)))

    jumps = await _pass(sessions, export, _noon(DAY) + timedelta(hours=2))

    assert [(jump.micros, jump.prior_micros) for jump in jumps] == [
        (23_860_000, 5_760_000)
    ]


async def test_a_jump_under_the_floor_is_not_reported(sessions) -> None:
    """Fifty cents from nothing is new, and too small to email about."""
    export = _Export(_line(DAY, 500_000, exported=_noon(DAY)))

    await _pass(sessions, export, _noon(DAY) - timedelta(hours=6))
    assert await _pass(sessions, export, _noon(DAY) + timedelta(hours=2)) == []


async def test_a_jump_is_reported_by_the_pass_that_crossed_the_floor(sessions) -> None:
    """Sixty cents by one pass and sixty more by the next: the second one reports."""
    early, late = _noon(DAY) - timedelta(hours=8), _noon(DAY)
    export = _Export(
        _line(DAY - timedelta(days=1), 100_000, exported=early - timedelta(hours=9)),
        _line(DAY, 600_000, exported=early, resource_name="first"),
        _line(DAY, 600_000, exported=late, resource_name="second"),
    )
    await _pass(sessions, export, early - timedelta(hours=7))

    assert await _pass(sessions, export, early + timedelta(hours=2)) == []
    jumps = await _pass(sessions, export, late + timedelta(hours=2))

    assert [jump.micros for jump in jumps] == [1_200_000]


async def test_a_jump_already_true_is_not_reported_again(sessions) -> None:
    """A later pass adds to a day that had already jumped, and stays quiet."""
    early, late = _noon(DAY) - timedelta(hours=8), _noon(DAY)
    export = _Export(
        _line(DAY - timedelta(days=1), 100_000, exported=early - timedelta(hours=9)),
        _line(DAY, 4_000_000, exported=early, resource_name="first"),
        _line(DAY, 2_780_000, exported=late, resource_name="second"),
    )
    await _pass(sessions, export, early - timedelta(hours=7))

    assert len(await _pass(sessions, export, early + timedelta(hours=2))) == 1
    assert await _pass(sessions, export, late + timedelta(hours=2)) == []


async def test_a_pass_catching_up_on_days_of_export_judges_each_day(sessions) -> None:
    """Five days import at once after missed passes; the jump is on the oldest."""
    first = DAY - timedelta(days=4)
    steady = [
        _line(day, 5_000_000, exported=_noon(day), service="Cloud SQL", sku="vCPU")
        for day in (DAY - timedelta(days=back) for back in range(12))
    ]
    export = _Export(*steady, _line(first, 6_780_000, exported=_noon(first)))
    await _pass(sessions, export, _noon(first) - timedelta(hours=2))

    jumps = await _pass(sessions, export, _noon(DAY) + timedelta(hours=2))

    assert jumps == [CostJump(first, "Artifact Registry", EGRESS, 6_780_000, 0)]


async def test_the_first_import_of_a_bill_reports_nothing(sessions) -> None:
    """With no bill held before the pass, every line would be new."""
    export = _Export(_line(DAY, 6_780_000, exported=_noon(DAY)))

    assert await _pass(sessions, export, _noon(DAY) + timedelta(hours=2)) == []


async def test_the_report_is_one_line_with_the_largest_jump_first(sessions) -> None:
    """One log line a pass, since a matched-log alert notifies once in five minutes."""
    export = _Export(
        *_week(5_760_000),
        _line(DAY, 23_860_000, exported=_noon(DAY)),
        _line(
            DAY,
            3_090_000,
            exported=_noon(DAY),
            service="Compute Engine",
            sku="Spot Preemptible N2 Instance Core running in Virginia",
        ),
    )
    async with sessions() as session:
        assert await watermark(session) is None
    await _pass(sessions, export, _noon(DAY - timedelta(days=1)))
    async with sessions() as session:
        since = await watermark(session)
    await sync_billing(sessions, export, now=_noon(DAY) + timedelta(hours=2))

    report = await jump_report(
        sessions, since=since, floor_micros=FLOOR, multiple=MULTIPLE
    )

    assert report == (
        "cost lines jumped n=2: "
        f"2026-11-10 Artifact Registry / {EGRESS} $23.86 (7-day avg $5.76); "
        "2026-11-10 Compute Engine / Spot Preemptible N2 Instance Core running in "
        "Virginia $3.09 (7-day avg $0.00)"
    )


async def test_a_pass_with_no_jump_reports_nothing(sessions) -> None:
    """A quiet pass writes no line, so the alert has nothing to match."""
    export = _Export(*_week(5_000_000))
    async with sessions() as session:
        since = await watermark(session)
    await sync_billing(sessions, export, now=_noon(DAY))

    assert (
        await jump_report(sessions, since=since, floor_micros=FLOOR, multiple=MULTIPLE)
        is None
    )
