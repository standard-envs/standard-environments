"""The owner closes a month of compute usage against Google's invoice (R13, AE5)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.tables import (
    ComputeBillLine,
    ComputeMonthClose,
    ComputeUsageAmount,
    ComputeUsageAttempt,
)
from ge_api.routers.compute_usage import get_invoice_totals
from ge_api.testing import as_user
from ge_core.metering.cost_classes import CostClass
from ge_core.metering.usage import AmountKind, UsageSource

OWNER = "dev-admin"
SEPT, OCT = "2026-09", "2026-10"


class _Invoice:
    """Google's totals per month, as the export query returns them."""

    def __init__(self, **months: tuple[int, int]) -> None:
        """Hold each month's (gross, credits) micro-dollars."""
        self.months = {
            month.replace("_", "-"): totals for month, totals in months.items()
        }

    async def invoice_total(self, month: str) -> tuple[int, int]:
        """The month's totals."""
        return self.months.get(month, (0, 0))


@pytest.fixture
def invoice(api_app):
    """Install a fake invoice source; set its months in each test."""
    fake = _Invoice()
    api_app.dependency_overrides[get_invoice_totals] = lambda: fake
    yield fake
    api_app.dependency_overrides.pop(get_invoice_totals, None)


@pytest.fixture(autouse=True)
def now(api_app):
    """Pin the API's clock to mid-November, so September and October have ended."""
    from ge_api.routers.compute_usage import get_now

    clock = {"now": datetime(2026, 11, 15, 12, tzinfo=UTC)}
    api_app.dependency_overrides[get_now] = lambda: clock["now"]
    yield clock
    api_app.dependency_overrides.pop(get_now, None)


def _line(
    micros: int,
    cost_class: CostClass,
    *,
    invoice_month: str = SEPT,
    booked_month: str | None = None,
    usage_date: date = date(2026, 9, 14),
    credits: int = 0,
) -> ComputeBillLine:
    """One imported line of *micros* gross."""
    return ComputeBillLine(
        line_key=uuid4().hex,
        usage_date=usage_date,
        invoice_month=invoice_month,
        booked_month=booked_month or invoice_month,
        service="Compute Engine",
        sku="N2 Instance Core running in Americas",
        sku_id="BB77-5FDA-69D9",
        usage_amount=Decimal(1),
        usage_unit="hour",
        cost_micros=micros,
        credits_micros=credits,
        cost_class=cost_class,
        cost_class_version="v",
        exported_at=datetime(2026, 9, 15, tzinfo=UTC),
        import_run_id=uuid4(),
    )


async def _close(client, month: str, user: str = OWNER):  # noqa: ANN001, ANN202
    """POST the close as *user*."""
    return await client.post(
        f"/admin/compute-usage/months/{month}/close", headers=as_user(user)
    )


async def test_a_month_matching_its_invoice_closes_with_no_difference(
    client, session, users, invoice
) -> None:
    """Always-on and platform lines plus credits equal the invoice exactly."""
    session.add_all(
        [
            _line(5_000_000, CostClass.ALWAYS_ON, credits=-1_000_000),
            _line(2_500_000, CostClass.PLATFORM),
        ]
    )
    await session.flush()
    invoice.months[SEPT] = (7_500_000, -1_000_000)

    response = await _close(client, SEPT)

    assert response.status_code == 201
    body = response.json()
    assert (body["always_on_micros"], body["platform_micros"]) == (5_000_000, 2_500_000)
    assert (body["difference_micros"], body["difference_credits_micros"]) == (0, 0)
    assert body["closed_by"] == OWNER


async def test_unattributed_cost_is_listed_on_its_own_line(
    client, session, users, invoice
) -> None:
    """$0.40 nobody can be charged for closes as its own line."""
    session.add(_line(400_000, CostClass.UNATTRIBUTED))
    await session.flush()
    invoice.months[SEPT] = (400_000, 0)

    body = (await _close(client, SEPT)).json()

    assert (body["unattributed_micros"], body["difference_micros"]) == (400_000, 0)


async def test_only_the_owner_closes_a_month(client, users, invoice) -> None:
    """A dev's admin reach stops at the books."""
    assert (await _close(client, SEPT, "dev-dev")).status_code == 403


async def test_a_month_closes_once(client, users, invoice) -> None:
    """The second close of a month is refused; the first one stands."""
    assert (await _close(client, SEPT)).status_code == 201

    response = await _close(client, SEPT)

    assert response.status_code == 409


async def test_a_restatement_after_the_close_lands_in_the_next_month(
    client, session, users, invoice
) -> None:
    """Covers AE5: September's close stands; October carries the $0.40 in and still
    reconciles, listing it as carried in from September."""
    session.add(_line(1_000_000, CostClass.ALWAYS_ON))
    await session.flush()
    invoice.months[SEPT] = (1_000_000, 0)
    assert (await _close(client, SEPT)).status_code == 201
    session.add_all(
        [
            # Imported after the close, so the sync booked it into October.
            _line(400_000, CostClass.ALWAYS_ON, booked_month=OCT),
            _line(
                2_000_000,
                CostClass.ALWAYS_ON,
                invoice_month=OCT,
                usage_date=date(2026, 10, 3),
            ),
        ]
    )
    await session.flush()
    invoice.months[OCT] = (2_000_000, 0)

    october = (await _close(client, OCT)).json()

    closed = await session.scalar(
        sa.select(ComputeMonthClose).where(ComputeMonthClose.invoice_month == SEPT)
    )
    assert closed is not None and closed.always_on_micros == 1_000_000
    assert (october["carried_in_micros"], october["carried_in_months"]) == (
        400_000,
        [SEPT],
    )
    assert october["difference_micros"] == 0


async def test_fractional_cents_reconcile_exactly_with_their_residual_listed(
    client, session, users, invoice
) -> None:
    """Three lines of $0.333333 allocated as one dollar: the micro-dollars match the
    invoice and the cent the attempt amounts rounded is one named line."""
    attempt = ComputeUsageAttempt(
        attempt_key="ge-x-agent",
        source=UsageSource.LIVE,
        user_id="dev-contributor",
        feature="benchmark",
        lane="gcpbatch",
        subject_kind="job",
        subject_id="x",
        provisioning_model="STANDARD",
        started_at=datetime(2026, 9, 14, 17, tzinfo=UTC),
    )
    session.add(attempt)
    session.add_all([_line(333_333, CostClass.RUN_COMPUTE) for _ in range(3)])
    await session.flush()
    session.add(
        ComputeUsageAmount(
            attempt_id=attempt.attempt_id,
            kind=AmountKind.ALLOCATED,
            account="user:dev-contributor",
            cents=100,
            booked_month=SEPT,
            allocation_run_id=uuid4(),
            allocation_service="Compute Engine",
            allocation_date=date(2026, 9, 14),
        )
    )
    await session.flush()
    invoice.months[SEPT] = (999_999, 0)

    body = (await _close(client, SEPT)).json()

    assert (body["user_micros"], body["rounding_residual_micros"]) == (1_000_000, -1)
    assert body["difference_micros"] == 0


async def test_no_export_table_refuses_the_close_saying_so(
    client, users, api_app
) -> None:
    """With nothing to total from, the close answers 503 and writes nothing."""
    api_app.dependency_overrides[get_invoice_totals] = lambda: None
    try:
        response = await _close(client, SEPT)
    finally:
        api_app.dependency_overrides.pop(get_invoice_totals, None)

    assert response.status_code == 503
    assert "GE_API_BILLING_EXPORT_TABLE" in response.json()["detail"]


async def test_an_unreadable_invoice_answers_502_saying_so(
    client, users, api_app
) -> None:
    """PR 1053 review: a BigQuery failure reading the invoice is a 502 with its reason,
    not a bare 500, and nothing is closed."""
    from ge_core.adapters.billing_export import BillingExportError

    class _Down:
        """An export whose invoice query fails."""

        async def invoice_total(self, month: str) -> tuple[int, int]:
            """Fail as the adapter does on a non-200 answer."""
            raise BillingExportError("BigQuery jobs.query answered HTTP 403")

    api_app.dependency_overrides[get_invoice_totals] = lambda: _Down()
    try:
        response = await _close(client, SEPT)
    finally:
        api_app.dependency_overrides.pop(get_invoice_totals, None)

    assert response.status_code == 502
    assert "HTTP 403" in response.json()["detail"]


async def test_a_closed_month_refuses_again_without_reading_the_invoice(
    client, users, invoice, api_app
) -> None:
    """PR 1053 review: a second close answers 409 even while BigQuery is down."""
    invoice.months[SEPT] = (0, 0)
    assert (await _close(client, SEPT)).status_code == 201

    class _Down:
        """An export that must not be read."""

        async def invoice_total(self, month: str) -> tuple[int, int]:
            """Fail if reached."""
            raise AssertionError("the invoice was read for a closed month")

    api_app.dependency_overrides[get_invoice_totals] = lambda: _Down()
    response = await _close(client, SEPT)

    assert response.status_code == 409


async def test_the_invoice_is_read_with_no_transaction_open(
    isolated_engine, users
) -> None:
    """PR 1053 review: the closed-month check ends its read before BigQuery is called,
    so no pooled connection sits idle in a transaction across that network wait."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.services.compute_usage import close_month

    seen: list[bool] = []

    class _Watching:
        """An export that notes whether its caller's session was mid-transaction."""

        async def invoice_total(self, month: str) -> tuple[int, int]:
            """Note the session's state; Google's total is zero."""
            seen.append(session.in_transaction())
            return 0, 0

    async with async_sessionmaker(isolated_engine)() as session:
        await close_month(session, SEPT, closed_by="dev-admin", invoice=_Watching())
        await session.commit()

    assert seen == [False]


async def test_a_month_that_has_not_ended_is_never_closed(
    client, session, users, invoice, now
) -> None:
    """Q13 (principal, 2026-10-18): a month closes only once it has ended on the bill
    day's calendar; until then the page offers no close and the route refuses one."""
    session.add(_line(1_000_000, CostClass.ALWAYS_ON, invoice_month=OCT))
    await session.flush()
    now["now"] = datetime(2026, 10, 18, 12, tzinfo=UTC)

    refused = await _close(client, OCT)
    months = (
        await client.get("/admin/compute-usage/months", headers=as_user(OWNER))
    ).json()["months"]

    assert refused.status_code == 409
    assert "has not ended" in refused.json()["detail"]
    assert {row["month"]: row["ended"] for row in months}[OCT] is False
    assert (await _close(client, "2026-12")).status_code == 409


async def test_an_import_during_the_invoice_read_is_read_again_under_the_lock(
    isolated_engine, users
) -> None:
    """PR 1053 review: a sync that books a late line between Google's total and the lock
    makes the close read that total again, so it records no false difference."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.services.compute_usage import close_month

    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with sessions() as setup:
        setup.add(_line(1_000_000, CostClass.ALWAYS_ON))
        await setup.commit()
    calls: list[int] = []

    class _LateExport:
        """Google's total; a late line is imported while the first read is in flight."""

        async def invoice_total(self, month: str) -> tuple[int, int]:
            """The total as Google holds it at each read."""
            calls.append(1)
            if len(calls) == 1:
                async with sessions() as sync:
                    sync.add(_line(500_000, CostClass.ALWAYS_ON))
                    await sync.commit()
                return 1_000_000, 0
            return 1_500_000, 0

    async with sessions() as session:
        row = await close_month(session, SEPT, closed_by=OWNER, invoice=_LateExport())
        await session.commit()

    assert (len(calls), row.invoice_micros, row.difference_micros) == (2, 1_500_000, 0)
