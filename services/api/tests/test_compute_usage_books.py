"""The usage books refuse edits and deletes, and outlive the rows they describe."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError

from ge_api.db.tables import (
    COMPUTE_USAGE_APPEND_ONLY_TABLES,
    ComputeBillLine,
    ComputeMarkup,
    ComputeMonthClose,
    ComputePrice,
    ComputeUsageAmount,
    ComputeUsageAttempt,
    ComputeUsageClose,
    ComputeUsageMeasurement,
    User,
)
from ge_core.metering.cost_classes import CostClass
from ge_core.metering.payer import AttemptOutcome, Payer
from ge_core.metering.usage import AmountKind, UsageSource

NOW = datetime(2026, 9, 14, 12, tzinfo=UTC)


def _attempt(user_id: str = "dev-contributor") -> ComputeUsageAttempt:
    """A Batch agent attempt shaped like the launch writer's row."""
    job_id = uuid4()
    return ComputeUsageAttempt(
        attempt_key=f"ge-{job_id}-agent",
        source=UsageSource.LIVE,
        user_id=user_id,
        feature="benchmark_run",
        lane="gcpbatch",
        subject_kind="job",
        subject_id=str(job_id),
        phase="agent",
        attempt_number=0,
        machine_type="n2-standard-4",
        vcpus=Decimal(4),
        memory_mib=16384,
        boot_disk_gib=50,
        region="us-east1",
        provisioning_model="STANDARD",
        started_at=NOW,
    )


async def _one_of_each(session) -> dict[str, object]:
    """One row in every books table, keyed by table name."""
    attempt = _attempt()
    session.add(attempt)
    await session.flush()
    line = ComputeBillLine(
        line_key="k",
        usage_date=date(2026, 9, 14),
        invoice_month="2026-09",
        booked_month="2026-09",
        service="Compute Engine",
        sku="N2 Instance Core running in Americas",
        sku_id="sku",
        batch_job_id=attempt.attempt_key,
        usage_amount=Decimal(4),
        usage_unit="hour",
        cost_micros=126_444,
        credits_micros=0,
        cost_class=CostClass.RUN_COMPUTE,
        cost_class_version="v",
        exported_at=NOW,
        import_run_id=uuid4(),
    )
    rows = {
        "compute_usage_closes": ComputeUsageClose(
            attempt_id=attempt.attempt_id,
            running_at=NOW,
            ended_at=NOW,
            outcome=AttemptOutcome.COMPLETED,
            payer=Payer.USER,
            payer_rule_version="v",
        ),
        "compute_bill_lines": line,
        "compute_prices": ComputePrice(
            sku="N2 Instance Core running in Americas",
            sku_id="sku",
            unit="hour",
            unit_price=Decimal("0.031611"),
            effective_from=date(2026, 8, 1),
        ),
        "compute_month_closes": ComputeMonthClose(
            invoice_month="2026-08",
            closed_by="dev-admin",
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
        ),
    }
    session.add_all(rows.values())
    await session.flush()
    amount = ComputeUsageAmount(
        attempt_id=attempt.attempt_id,
        kind=AmountKind.BILLED,
        account="user:dev-contributor",
        cents=13,
        booked_month="2026-09",
        bill_line_id=line.line_id,
    )
    measured = ComputeUsageMeasurement(
        attempt_id=attempt.attempt_id,
        trial_memory_peak_mib=3072,
        trial_cpu_peak_cores=Decimal("1.5"),
        samples=4,
        interval_seconds=Decimal("5"),
    )
    session.add_all([amount, measured])
    await session.flush()
    markup = await session.scalar(sa.select(ComputeMarkup))
    return {
        **rows,
        "compute_usage_attempts": attempt,
        "compute_usage_amounts": amount,
        "compute_usage_measurements": measured,
        "compute_markups": markup,
    }


@pytest.mark.parametrize("table", COMPUTE_USAGE_APPEND_ONLY_TABLES)
@pytest.mark.parametrize("statement", ["UPDATE", "DELETE"])
async def test_every_books_table_refuses_edits(session, users, table, statement):
    """An UPDATE or DELETE on any books table is refused by its trigger."""
    rows = await _one_of_each(session)
    model = type(rows[table])
    query = (
        sa.update(model).values(recorded_at=NOW)
        if statement == "UPDATE"
        else sa.delete(model)
    )
    if table == "compute_month_closes":
        query = (
            sa.update(model).values(closed_by="x")
            if statement == "UPDATE"
            else sa.delete(model)
        )
    savepoint = await session.begin_nested()
    with pytest.raises(DBAPIError, match="append-only"):
        await session.execute(query)
    await savepoint.rollback()


async def test_the_markup_starts_at_twice_cost(session):
    """The migration seeds one 2.0 markup from the first billed day."""
    markup = (await session.scalars(sa.select(ComputeMarkup))).one()
    assert (markup.multiplier, markup.effective_from) == (
        Decimal("2.0"),
        date(2026, 8, 1),
    )


async def test_a_deleted_user_leaves_their_usage_in_place(session, users):
    """Covers AE8: records and amounts hold soft references, so a delete keeps them."""
    session.add(User(user_id="leaver", role="contributor", display_name="Leaver"))
    await session.flush()
    attempt = _attempt("leaver")
    session.add(attempt)
    await session.flush()
    session.add(
        ComputeUsageAmount(
            attempt_id=attempt.attempt_id,
            kind=AmountKind.ESTIMATE,
            account="user:leaver",
            cents=25,
            booked_month="2026-09",
        )
    )
    await session.flush()

    await session.execute(sa.delete(User).where(User.user_id == "leaver"))
    await session.flush()

    kept = await session.scalar(
        sa.select(sa.func.count())
        .select_from(ComputeUsageAmount)
        .join(ComputeUsageAttempt)
        .where(ComputeUsageAttempt.user_id == "leaver")
    )
    assert kept == 1
