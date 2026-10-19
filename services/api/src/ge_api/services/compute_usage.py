"""The compute usage books' monthly view and close (R13; KTD14).

A month is the invoice month its bill lines are booked into. Its cost lines sum the
lines in micro-dollars: user and platform shares of run compute (by the day's latest
allocation run), platform lines, always-on lines and unattributed lines. Two named
reconciling lines sit beside them: restatements carried in from earlier closed months,
and the cents the per-attempt amounts rounded away. The month reconciles when its
lines less the carried-in ones equal Google's invoice for it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Any, Protocol
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    ComputeBillLine,
    ComputeMarkup,
    ComputeMonthClose,
    ComputeUsageAmount,
    ComputeUsageAttempt,
    ComputeUsageClose,
)
from ge_core.metering.cost_classes import CostClass
from ge_core.metering.pricing import (
    CLOUD_RUN_LANE,
    LANE_SERVICE,
    OTHER_PART,
    is_gpu_part,
    part_of,
)
from ge_core.metering.usage import (
    BILL_DAY,
    IMPORT_LOCK,
    PLATFORM_COMPUTE_ACCOUNT,
    AmountKind,
    month_of,
)

MICROS_PER_CENT = 10_000


class InvoiceTotals(Protocol):
    """Google's own total for one invoice month (`BillingExport` reads it)."""

    async def invoice_total(self, month: str) -> tuple[int, int]:
        """The month's gross cost and credits, in micro-dollars."""
        ...


def month_ended(month: str, now: datetime) -> bool:
    """Whether *month* (`YYYY-MM`) is over on the bill day's calendar at *now*."""
    return month < month_of(now)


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
    #: The always-on line by bill service (Cloud SQL, Compute Engine, ...).
    always_on_by_service: dict[str, int] = field(default_factory=dict)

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
    by_service = await session.execute(
        sa.select(ComputeBillLine.service, sa.func.sum(ComputeBillLine.cost_micros))
        .where(booked, ComputeBillLine.cost_class == CostClass.ALWAYS_ON)
        .group_by(ComputeBillLine.service)
        .order_by(sa.func.sum(ComputeBillLine.cost_micros).desc())
    )
    lines.always_on_by_service = {
        name: int(cost or 0) for name, cost in by_service.tuples()
    }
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
    latest = _latest_runs(month)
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


async def _refuse_if_closed(session: AsyncSession, month: str) -> None:
    """Raise `MonthAlreadyClosed` when *month* already has its close row."""
    if await session.scalar(
        sa.select(ComputeMonthClose.close_id).where(
            ComputeMonthClose.invoice_month == month
        )
    ):
        raise MonthAlreadyClosed(f"{month} is already closed")


async def _booked_lines(session: AsyncSession, month: str) -> int:
    """How many bill lines are booked into *month*; the books only ever add rows."""
    return int(
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(ComputeBillLine)
            .where(ComputeBillLine.booked_month == month)
        )
        or 0
    )


async def close_month(
    session: AsyncSession, month: str, *, closed_by: str, invoice: InvoiceTotals
) -> ComputeMonthClose:
    """Lock *month* with one close row: each line, the invoice and the differences.

    Google's total is read first, so the import lock is held across BigQuery only when
    a sync booked into the month during that read; then the total is read again.
    """
    began = not session.in_transaction()
    await _refuse_if_closed(session, month)  # a repeat needs no BigQuery read
    booked = await _booked_lines(session, month)
    if began:  # end our own read, so no connection idles in it across BigQuery
        await session.rollback()
    invoice_micros, invoice_credits = await invoice.invoice_total(month)
    await session.execute(
        sa.select(sa.func.pg_advisory_xact_lock(sa.func.hashtext(IMPORT_LOCK)))
    )
    await _refuse_if_closed(session, month)  # a close that landed while we read
    if await _booked_lines(session, month) != booked:
        invoice_micros, invoice_credits = await invoice.invoice_total(month)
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


# The owner's reading views (R15-R18). A user-month is the attempts that started in
# that month on the bill's own day (`BILL_DAY`); the lines and the close
# above are the money booked into it. Each attempt carries three numbers, and a
# number with no value carries one named state instead, so no blank reads as $0.00.

#: Google exports a day's usage over the next day or so (probe 2026-10-18: each
#: partition holds usage from the day before), so the newest imported day and the
#: one before it are still filling.
EXPORT_FILLING_DAYS = 1


class NumberState(StrEnum):
    """Why an attempt's number has no value yet, or `value` when it has one."""

    VALUE = "value"
    RUNNING = "running"
    UNPRICED = "unpriced"
    PENDING_EXPORT = "pending_export"
    NOT_BILLED_PER_RUN = "not_billed_per_run"
    UNMATCHED = "unmatched"


@dataclass(frozen=True, slots=True)
class Number:
    """One of an attempt's three numbers: cents, or the state saying why none."""

    cents: int | None
    state: NumberState


@dataclass(slots=True)
class PartCents:
    """What one part (`pricing.part_of`) of an attempt billed and was allocated."""

    billed: int | None = None
    allocated: int | None = None


@dataclass(frozen=True, slots=True)
class AttemptView:
    """One attempt as the drill-down shows it."""

    attempt: ComputeUsageAttempt
    close: ComputeUsageClose | None
    estimate: Number
    billed: Number
    allocated: Number
    #: Its billed and allocated cents by part (`pricing.part_of`).
    parts: dict[str, PartCents] = field(default_factory=dict)

    @property
    def outcome(self) -> str:
        """How it ended, or `running`."""
        return self.close.outcome.value if self.close is not None else "running"


@dataclass(frozen=True, slots=True)
class Markup:
    """The markup row prices are shown at."""

    markup_id: UUID
    multiplier: Decimal
    effective_from: date

    def price(self, cents: int) -> int:
        """*cents* at this markup, whole cents half up."""
        return int((cents * self.multiplier).quantize(Decimal(1), ROUND_HALF_UP))


async def current_markup(session: AsyncSession, today: date) -> Markup | None:
    """The markup row in effect *today*."""
    row = await session.scalar(
        sa.select(ComputeMarkup)
        .where(ComputeMarkup.effective_from <= today)
        .order_by(ComputeMarkup.effective_from.desc())
        .limit(1)
    )
    return (
        Markup(row.markup_id, Decimal(row.multiplier), row.effective_from)
        if row
        else None
    )


def _month_bounds(month: str) -> tuple[datetime, datetime]:
    """The month's first and next month's first instant, on the bill's day."""
    year, number = (int(part) for part in month.split("-"))
    start = datetime(year, number, 1, tzinfo=BILL_DAY)
    following = datetime(year + number // 12, number % 12 + 1, 1, tzinfo=BILL_DAY)
    return start, following


async def attempt_views(
    session: AsyncSession, month: str, *, user_id: str | None = None
) -> list[AttemptView]:
    """Every attempt started in *month* (one user's when named), newest first."""
    start, end = _month_bounds(month)
    where = [
        ComputeUsageAttempt.started_at >= start,
        ComputeUsageAttempt.started_at < end,
    ]
    if user_id is not None:
        where.append(ComputeUsageAttempt.user_id == user_id)
    rows = (
        (
            await session.execute(
                sa.select(ComputeUsageAttempt, ComputeUsageClose)
                .outerjoin(
                    ComputeUsageClose,
                    ComputeUsageClose.attempt_id == ComputeUsageAttempt.attempt_id,
                )
                .where(*where)
                .order_by(
                    ComputeUsageAttempt.started_at.desc(),
                    ComputeUsageAttempt.attempt_key,
                )
            )
        )
        .tuples()
        .all()
    )
    if not rows:
        return []
    # The ids stay in SQL: asyncpg binds at most 32,767 parameters per query.
    ids = sa.select(ComputeUsageAttempt.attempt_id).where(*where)
    estimates: dict[UUID, int] = {}
    billed: dict[UUID, int] = {}
    allocated: dict[UUID, int] = {}
    parts: dict[UUID, dict[str, PartCents]] = {}
    latest = _latest_runs()
    amounts = await session.execute(
        sa.select(
            ComputeUsageAmount.attempt_id,
            ComputeUsageAmount.kind,
            ComputeUsageAmount.cents,
            ComputeUsageAmount.part,
            ComputeBillLine.sku,
        )
        .outerjoin(
            ComputeBillLine, ComputeBillLine.line_id == ComputeUsageAmount.bill_line_id
        )
        .where(
            ComputeUsageAmount.attempt_id.in_(ids),
            sa.or_(
                ComputeUsageAmount.kind != AmountKind.ALLOCATED,
                ComputeUsageAmount.allocation_run_id.in_(
                    sa.select(latest.c.allocation_run_id).where(latest.c.rank == 1)
                ),
            ),
        )
    )
    for attempt_id, kind, cents, part, sku in amounts.tuples():
        if kind is AmountKind.ESTIMATE:
            estimates[attempt_id] = cents
            continue
        # An allocated row from before parts has none and reads as `other`: no attempt
        # had recorded a GPU when parts shipped (production, 2026-10-18), so none holds
        # GPU dollars, and an open month's next allocation pass rewrites it with parts.
        name = part or (part_of(sku) if sku else OTHER_PART)
        cell = parts.setdefault(attempt_id, {}).setdefault(name, PartCents())
        if kind is AmountKind.ALLOCATED:
            allocated[attempt_id] = allocated.get(attempt_id, 0) + cents
            cell.allocated = (cell.allocated or 0) + cents
        else:
            billed[attempt_id] = billed.get(attempt_id, 0) + cents
            cell.billed = (cell.billed or 0) + cents
    newest_day = await session.scalar(
        sa.select(sa.func.max(ComputeBillLine.usage_date))
    )
    return [
        _view(
            attempt,
            close,
            estimates,
            billed,
            allocated,
            newest_day,
            parts.get(attempt.attempt_id, {}),
        )
        for attempt, close in rows
    ]


def _latest_runs(month: str | None = None) -> sa.Subquery:
    """Each (service, day)'s allocation runs ranked newest first, among those booked
    into *month* when named; the worker's `_latest_split` keeps the same order."""
    where = [ComputeUsageAmount.kind == AmountKind.ALLOCATED]
    if month is not None:
        where.append(ComputeUsageAmount.booked_month == month)
    return (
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
        .where(*where)
        .subquery()
    )


def _view(
    attempt: ComputeUsageAttempt,
    close: ComputeUsageClose | None,
    estimates: dict[UUID, int],
    billed: dict[UUID, int],
    allocated: dict[UUID, int],
    newest_day: date | None,
    parts: dict[str, PartCents],
) -> AttemptView:
    """The attempt's three numbers, each a value or the state saying why not."""
    key = attempt.attempt_id

    def number(found: dict[UUID, int], missing: NumberState) -> Number:
        """The value in *found*, else running while open, else *missing*."""
        if key in found:
            return Number(found[key], NumberState.VALUE)
        return Number(None, NumberState.RUNNING if close is None else missing)

    filling = (
        close is None
        or newest_day is None
        or (
            close.ended_at.astimezone(BILL_DAY).date()
            >= newest_day - timedelta(days=EXPORT_FILLING_DAYS)
        )
    )
    waiting = NumberState.PENDING_EXPORT if filling else NumberState.UNMATCHED
    per_run = attempt.lane != CLOUD_RUN_LANE
    return AttemptView(
        attempt,
        close,
        number(estimates, NumberState.UNPRICED),
        number(billed, waiting)
        if per_run
        else Number(None, NumberState.NOT_BILLED_PER_RUN),
        number(allocated, waiting),
        parts,
    )


@dataclass
class Totals:
    """Summed numbers for a group of attempts, with how many lack each one."""

    attempts: int = 0
    estimate_cents: int = 0
    billed_cents: int = 0
    allocated_cents: int = 0
    running: int = 0
    unpriced: int = 0
    pending_export: int = 0
    unmatched: int = 0
    gpu_billed_cents: int = 0
    gpu_allocated_cents: int = 0

    def add(self, view: AttemptView) -> None:
        """Count *view* in."""
        self.attempts += 1
        for part, cents in view.parts.items():
            if is_gpu_part(part):
                self.gpu_billed_cents += cents.billed or 0
                self.gpu_allocated_cents += cents.allocated or 0
        self.estimate_cents += view.estimate.cents or 0
        self.billed_cents += view.billed.cents or 0
        self.allocated_cents += view.allocated.cents or 0
        self.running += view.close is None
        self.unpriced += view.estimate.state is NumberState.UNPRICED
        self.pending_export += NumberState.PENDING_EXPORT in (
            view.billed.state,
            view.allocated.state,
        )
        self.unmatched += NumberState.UNMATCHED in (
            view.billed.state,
            view.allocated.state,
        )


def totals_by(
    views: Iterable[AttemptView], key: Callable[[AttemptView], str]
) -> dict[str, Totals]:
    """*views* summed per *key*, in first-seen order."""
    found: dict[str, Totals] = {}
    for view in views:
        found.setdefault(key(view), Totals()).add(view)
    return found


@dataclass
class Accuracy:
    """One lane's estimate set against billed and against allocated, over the attempts
    that have both numbers, so a missing one never reads as a miss."""

    lane: str
    billed_per_run: bool = True
    billed_attempts: int = 0
    estimate_for_billed_cents: int = 0
    billed_cents: int = 0
    allocated_attempts: int = 0
    estimate_for_allocated_cents: int = 0
    allocated_cents: int = 0


def accuracy(views: Iterable[AttemptView]) -> list[Accuracy]:
    """Per lane, estimate against billed and estimate against allocated (R17)."""
    found: dict[str, Accuracy] = {}
    for view in views:
        if view.estimate.cents is None:
            continue
        row = found.setdefault(view.attempt.lane, Accuracy(view.attempt.lane))
        if view.billed.state is NumberState.NOT_BILLED_PER_RUN:
            row.billed_per_run = False
        if view.billed.cents is not None:
            row.billed_attempts += 1
            row.estimate_for_billed_cents += view.estimate.cents
            row.billed_cents += view.billed.cents
        if view.allocated.cents is not None:
            row.allocated_attempts += 1
            row.estimate_for_allocated_cents += view.estimate.cents
            row.allocated_cents += view.allocated.cents
    return sorted(found.values(), key=lambda row: row.lane)


@dataclass
class CloudRunDay:
    """One bill day's Cloud Run jobs pool beside its metered executions' estimates; a
    pool well above them points at executions that skipped the meter."""

    day: date
    pool_micros: int = 0
    executions: int = 0
    unpriced: int = 0
    estimate_cents: int = 0


async def cloud_run_days(
    session: AsyncSession, month: str, views: Iterable[AttemptView]
) -> list[CloudRunDay]:
    """Each day of *month* with a Cloud Run jobs pool or an execution started on it."""
    start, end = _month_bounds(month)
    found: dict[date, CloudRunDay] = {}
    pools = await session.execute(
        sa.select(ComputeBillLine.usage_date, sa.func.sum(ComputeBillLine.cost_micros))
        .where(
            ComputeBillLine.service == LANE_SERVICE[CLOUD_RUN_LANE],
            ComputeBillLine.cost_class == CostClass.RUN_COMPUTE,
            ComputeBillLine.usage_date >= start.date(),
            ComputeBillLine.usage_date < end.date(),
        )
        .group_by(ComputeBillLine.usage_date)
    )
    for day, micros in pools.tuples():
        found[day] = CloudRunDay(day, pool_micros=int(micros or 0))
    for view in views:
        if view.attempt.lane != CLOUD_RUN_LANE:
            continue
        day = view.attempt.started_at.astimezone(BILL_DAY).date()
        row = found.setdefault(day, CloudRunDay(day))
        row.executions += 1
        row.unpriced += view.estimate.cents is None
        row.estimate_cents += view.estimate.cents or 0
    return sorted(found.values(), key=lambda row: row.day)


def _cents_key(cents: int | None) -> tuple[bool, int]:
    """A number's sort key: a real amount, even 0 or negative, ranks above none."""
    return (cents is not None, cents or 0)


_SORTS: dict[str, Callable[[AttemptView], Any]] = {
    "started": lambda view: view.attempt.started_at,
    "estimate": lambda view: _cents_key(view.estimate.cents),
    "billed": lambda view: _cents_key(view.billed.cents),
    "outcome": lambda view: view.outcome,
}


def attempt_page(
    views: Sequence[AttemptView], *, sort: str, page: int, page_size: int
) -> tuple[list[AttemptView], int]:
    """One page of *views*, largest or newest first by *sort*, and the total count."""
    ordered = sorted(views, key=_SORTS[sort], reverse=True)
    first = (page - 1) * page_size
    return ordered[first : first + page_size], len(ordered)


async def months(session: AsyncSession) -> list[tuple[str, bool, date | None]]:
    """Every month the books hold, newest first: (month, closed, newest usage day)."""
    booked = await session.execute(
        sa.select(
            ComputeBillLine.booked_month, sa.func.max(ComputeBillLine.usage_date)
        ).group_by(ComputeBillLine.booked_month)
    )
    found: dict[str, date | None] = dict(booked.tuples().all())
    started = await session.scalars(
        sa.select(
            sa.func.to_char(
                sa.func.timezone(BILL_DAY.key, ComputeUsageAttempt.started_at),
                "YYYY-MM",
            )
        ).distinct()
    )
    for month in started:
        found.setdefault(month, None)
    closed = set(await session.scalars(sa.select(ComputeMonthClose.invoice_month)))
    return [
        (month, month in closed, found[month]) for month in sorted(found, reverse=True)
    ]


async def month_close(session: AsyncSession, month: str) -> ComputeMonthClose | None:
    """The month's close row, if it is closed."""
    return await session.scalar(
        sa.select(ComputeMonthClose).where(ComputeMonthClose.invoice_month == month)
    )
