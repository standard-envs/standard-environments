"""The compute usage books' monthly view and close (R13; KTD14).

A month is the invoice month its bill lines are booked into. Its cost lines sum the
lines in micro-dollars: user and platform shares of run compute (by the day's latest
allocation run), platform lines, always-on lines and unattributed lines. Two named
reconciling lines sit beside them: restatements carried in from earlier closed months,
and the cents the per-attempt amounts rounded away. The month reconciles when its
lines less the carried-in ones equal Google's invoice for it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Protocol

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import ComputeBillLine, ComputeMonthClose, ComputeUsageAmount
from ge_core.metering.cost_classes import CostClass
from ge_core.metering.usage import PLATFORM_COMPUTE_ACCOUNT, AmountKind

MICROS_PER_CENT = 10_000


class InvoiceTotals(Protocol):
    """Google's own total for one invoice month (`BillingExport` reads it)."""

    async def invoice_total(self, month: str) -> tuple[int, int]:
        """The month's gross cost and credits, in micro-dollars."""
        ...


#: The lock the billing sync takes per window (`ge_worker.billing_sync`).
IMPORT_LOCK = "compute_bill_import"


class MonthAlreadyClosed(Exception):
    """The month has a close row; it is locked and closes once."""


@dataclass
class MonthLines:
    """One month's cost lines and reconciling lines, in micro-dollars."""

    month: str
    user_micros: int = 0
    platform_micros: int = 0
    always_on_micros: int = 0
    unattributed_micros: int = 0
    credits_micros: int = 0
    carried_in_micros: int = 0
    carried_in_credits_micros: int = 0
    carried_in_months: list[str] = field(default_factory=list)
    rounding_residual_micros: int = 0
    latest_usage_date: date | None = None

    @property
    def total_micros(self) -> int:
        """Every line booked into the month, gross."""
        return (
            self.user_micros
            + self.platform_micros
            + self.always_on_micros
            + self.unattributed_micros
            + self.rounding_residual_micros
        )


async def month_lines(session: AsyncSession, month: str) -> MonthLines:
    """Sum the month's booked bill lines into its cost and reconciling lines."""
    lines = MonthLines(month)
    booked = ComputeBillLine.booked_month == month
    by_class = await session.execute(
        sa.select(
            ComputeBillLine.cost_class,
            sa.func.sum(ComputeBillLine.cost_micros),
            sa.func.sum(ComputeBillLine.credits_micros),
        )
        .where(booked)
        .group_by(ComputeBillLine.cost_class)
    )
    run_compute = 0
    for cost_class, cost, credits in by_class.tuples():
        lines.credits_micros += int(credits or 0)
        if cost_class is CostClass.PLATFORM:
            lines.platform_micros += int(cost or 0)
        elif cost_class is CostClass.ALWAYS_ON:
            lines.always_on_micros += int(cost or 0)
        elif cost_class is CostClass.UNATTRIBUTED:
            lines.unattributed_micros += int(cost or 0)
        else:
            run_compute = int(cost or 0)
    carried = await session.execute(
        sa.select(
            ComputeBillLine.invoice_month,
            sa.func.sum(ComputeBillLine.cost_micros),
            sa.func.sum(ComputeBillLine.credits_micros),
        )
        .where(booked, ComputeBillLine.invoice_month != month)
        .group_by(ComputeBillLine.invoice_month)
        .order_by(ComputeBillLine.invoice_month)
    )
    for invoice_month, cost, credits in carried.tuples():
        lines.carried_in_months.append(invoice_month)
        lines.carried_in_micros += int(cost or 0)
        lines.carried_in_credits_micros += int(credits or 0)
    lines.latest_usage_date = await session.scalar(
        sa.select(sa.func.max(ComputeBillLine.usage_date)).where(booked)
    )
    allocated, covered = await _allocated(session, month)
    lines.user_micros = allocated.get("user", 0) * MICROS_PER_CENT
    lines.platform_micros += allocated.get("platform", 0) * MICROS_PER_CENT
    # Run compute on a day nothing ran (no allocation) has no one to charge.
    lines.unattributed_micros += run_compute - covered
    lines.rounding_residual_micros = covered - sum(allocated.values()) * MICROS_PER_CENT
    return lines


async def _allocated(session: AsyncSession, month: str) -> tuple[dict[str, int], int]:
    """Cents per side (user or platform) from each (service, day)'s latest allocation
    run booked into *month*, and the run-compute micro-dollars those days hold."""
    latest = (
        sa.select(
            ComputeUsageAmount.allocation_run_id,
            sa.func.row_number()
            .over(
                partition_by=(
                    ComputeUsageAmount.allocation_service,
                    ComputeUsageAmount.allocation_date,
                ),
                order_by=ComputeUsageAmount.recorded_at.desc(),
            )
            .label("rank"),
            ComputeUsageAmount.allocation_service,
            ComputeUsageAmount.allocation_date,
        )
        .where(
            ComputeUsageAmount.kind == AmountKind.ALLOCATED,
            ComputeUsageAmount.booked_month == month,
        )
        .subquery()
    )
    runs = sa.select(latest.c.allocation_run_id).where(latest.c.rank == 1)
    side = sa.case(
        (ComputeUsageAmount.account == PLATFORM_COMPUTE_ACCOUNT, "platform"),
        else_="user",
    )
    cents = await session.execute(
        sa.select(side, sa.func.sum(ComputeUsageAmount.cents))
        .where(ComputeUsageAmount.allocation_run_id.in_(runs))
        .group_by(side)
    )
    days = (
        sa.select(latest.c.allocation_service, latest.c.allocation_date)
        .where(latest.c.rank == 1)
        .distinct()
        .subquery()
    )
    covered = await session.scalar(
        sa.select(sa.func.coalesce(sa.func.sum(ComputeBillLine.cost_micros), 0))
        .join(
            days,
            sa.and_(
                ComputeBillLine.service == days.c.allocation_service,
                ComputeBillLine.usage_date == days.c.allocation_date,
            ),
        )
        .where(
            ComputeBillLine.booked_month == month,
            ComputeBillLine.cost_class == CostClass.RUN_COMPUTE,
        )
    )
    return {name: int(total or 0) for name, total in cents.tuples()}, int(covered or 0)


async def close_month(
    session: AsyncSession, month: str, *, closed_by: str, invoice: InvoiceTotals
) -> ComputeMonthClose:
    """Lock *month* with one close row: each line, the invoice and the differences.

    Google's total is read first, so the import lock is never held across BigQuery;
    under it, no sync window can book into the month between the sums and the row.
    """
    invoice_micros, invoice_credits = await invoice.invoice_total(month)
    await session.execute(
        sa.select(sa.func.pg_advisory_xact_lock(sa.func.hashtext(IMPORT_LOCK)))
    )
    if await session.scalar(
        sa.select(ComputeMonthClose.close_id).where(
            ComputeMonthClose.invoice_month == month
        )
    ):
        raise MonthAlreadyClosed(f"{month} is already closed")
    lines = await month_lines(session, month)
    row = ComputeMonthClose(
        invoice_month=month,
        closed_by=closed_by,
        user_micros=lines.user_micros,
        platform_micros=lines.platform_micros,
        always_on_micros=lines.always_on_micros,
        unattributed_micros=lines.unattributed_micros,
        credits_micros=lines.credits_micros,
        carried_in_micros=lines.carried_in_micros,
        carried_in_months=lines.carried_in_months,
        rounding_residual_micros=lines.rounding_residual_micros,
        invoice_micros=invoice_micros,
        invoice_credits_micros=invoice_credits,
        difference_micros=lines.total_micros - lines.carried_in_micros - invoice_micros,
        difference_credits_micros=(
            lines.credits_micros - lines.carried_in_credits_micros - invoice_credits
        ),
        latest_usage_date=lines.latest_usage_date,
    )
    session.add(row)
    await session.flush()
    return row
