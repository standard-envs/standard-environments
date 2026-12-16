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
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from functools import cache
from typing import Any, Protocol
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    ComputeBillLine,
    ComputeMarkup,
    ComputeMonthClose,
    ComputePrice,
    ComputeUsageAmount,
    ComputeUsageAttempt,
    ComputeUsageAttemptNumbers,
    ComputeUsageClose,
    ComputeUsageMonthAsk,
    ComputeUsageMonthLines,
    Organization,
    TransferUsageEvent,
)
from ge_core.metering.charges import charge_cents, transfer_charge_cents
from ge_core.metering.cost_classes import CostClass
from ge_core.metering.payer import AttemptOutcome, Payer
from ge_core.metering.pricing import (
    CLOUD_RUN_LANE,
    LANE_SERVICE,
    MICROS_PER_CENT,
    OTHER_PART,
    TRANSFER_SKU,
    TransferKind,
    TransferSku,
    is_gpu_part,
    is_transfer_bill_line,
    part_of,
)
from ge_core.metering.usage import (
    BILL_DAY,
    IMPORT_LOCK,
    PLATFORM_COMPUTE_ACCOUNT,
    AmountKind,
    month_of,
)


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


@dataclass(slots=True)
class AttemptNumbers:
    """An attempt's summed amounts: one cents value per kind (None when it has no such
    amount) and its billed and allocated cents by part."""

    estimate: int | None = None
    billed: int | None = None
    allocated: int | None = None
    parts: dict[str, PartCents] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AttemptFacts:
    """The attempt columns the month reads group and sort by."""

    attempt_id: UUID
    attempt_key: str
    user_id: str | None
    feature: str
    lane: str
    started_at: datetime
    organization_id: str | None = None
    subject_kind: str = ""
    subject_id: str = ""
    charge_micros_per_second: Decimal | None = None


@dataclass(frozen=True, slots=True)
class CloseFacts:
    """The close columns the month reads use."""

    ended_at: datetime
    payer: Payer
    outcome: AttemptOutcome
    running_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class AttemptView:
    """One attempt as the drill-down shows it."""

    attempt: AttemptFacts
    close: CloseFacts | None
    estimate: Number
    billed: Number
    allocated: Number
    #: Its billed and allocated cents by part (`pricing.part_of`).
    parts: dict[str, PartCents] = field(default_factory=dict)
    #: What the account is charged for it; None for no charge (`charge_cents`).
    charge_cents: int | None = None

    @property
    def outcome(self) -> str:
        """How it ended, or `running`."""
        return self.close.outcome.value if self.close is not None else "running"


#: Jobs no user submitted are grouped under this id.
PLATFORM_USER = "platform"


def user_of(view: AttemptView) -> str:
    """The user-month a view belongs to; platform names a job no user submitted."""
    return view.attempt.user_id or PLATFORM_USER


#: Attempts with no organization are grouped under this id.
PLATFORM_ORGANIZATION = "platform"


def organization_of(view: AttemptView) -> str:
    """The organization a view belongs to; platform names an attempt with none."""
    return view.attempt.organization_id or PLATFORM_ORGANIZATION


@dataclass(frozen=True, slots=True)
class OrganizationFacts:
    """What the page names an organization by; all None for attempts with none."""

    name: str | None = None
    kind: str | None = None
    created_by: str | None = None


@dataclass(frozen=True, slots=True)
class TransferEventFacts:
    """Transfer event fields read by monthly charges and owner reconciliation."""

    organization_id: str | None
    user_id: str | None
    feature: str
    direction: str
    transfer_kind: str
    bytes: int
    cost_micros: Decimal | None
    charge_micros: Decimal | None
    payer: Payer
    occurred_at: datetime


@dataclass(slots=True)
class TransferCategorySummary:
    """Monthly volume, estimated cost and charged cents for one transfer category."""

    events: int = 0
    bytes: int = 0
    estimated_cost_cents: int = 0
    charged_cents: int = 0
    unpriced_events: int = 0


@dataclass(slots=True)
class TransferMonthSummary:
    """Owner-only monthly transfer reconciliation: estimated vs charged vs billed."""

    estimated_cost_cents: int = 0
    charged_cents: int = 0
    billed_cents: int = 0
    unpriced_events: int = 0
    by_category: dict[str, TransferCategorySummary] = field(default_factory=dict)


async def transfer_events_for_month(
    session: AsyncSession, month: str
) -> list[TransferEventFacts]:
    """Every `transfer_usage_events` row in Pacific bill month *month*."""
    start, end = _month_bounds(month)
    rows = (
        await session.execute(
            sa.select(
                TransferUsageEvent.organization_id,
                TransferUsageEvent.user_id,
                TransferUsageEvent.feature,
                TransferUsageEvent.direction,
                TransferUsageEvent.transfer_kind,
                TransferUsageEvent.bytes,
                TransferUsageEvent.cost_micros,
                TransferUsageEvent.charge_micros,
                TransferUsageEvent.payer,
                TransferUsageEvent.occurred_at,
            ).where(
                TransferUsageEvent.occurred_at >= start,
                TransferUsageEvent.occurred_at < end,
            )
        )
    ).all()
    return [
        TransferEventFacts(
            organization_id=row.organization_id,
            user_id=row.user_id,
            feature=row.feature,
            direction=row.direction,
            transfer_kind=row.transfer_kind,
            bytes=int(row.bytes),
            cost_micros=None if row.cost_micros is None else Decimal(row.cost_micros),
            charge_micros=(
                None if row.charge_micros is None else Decimal(row.charge_micros)
            ),
            payer=row.payer,
            occurred_at=row.occurred_at,
        )
        for row in rows
    ]


async def transfer_billed_cents(session: AsyncSession, month: str) -> int:
    """Whole cents of egress/NAT bill lines booked in *month* outside `RUN_COMPUTE`."""
    rows = (
        await session.execute(
            sa.select(
                ComputeBillLine.service,
                ComputeBillLine.sku,
                ComputeBillLine.resource_name,
                sa.func.sum(ComputeBillLine.cost_micros),
            )
            .where(
                ComputeBillLine.booked_month == month,
                ComputeBillLine.cost_class != CostClass.RUN_COMPUTE,
            )
            .group_by(
                ComputeBillLine.service,
                ComputeBillLine.sku,
                ComputeBillLine.resource_name,
            )
        )
    ).tuples()
    micros = sum(
        (
            int(cost or 0)
            for service, sku, resource_name, cost in rows
            if is_transfer_bill_line(service, sku, resource_name)
        ),
        0,
    )
    return transfer_charge_cents(Decimal(micros))


def summarize_transfer_month(
    events: Sequence[TransferEventFacts], *, billed_cents: int = 0
) -> TransferMonthSummary:
    """Aggregate transfer events into owner-only estimated cost, charged and billed."""
    total_cost = Decimal(0)
    total_charge = Decimal(0)
    unpriced = 0
    cat_cost: dict[str, Decimal] = {}
    cat_charge: dict[str, Decimal] = {}
    cat_events: dict[str, int] = {}
    cat_bytes: dict[str, int] = {}
    cat_unpriced: dict[str, int] = {}
    for event in events:
        try:
            category = TRANSFER_SKU[TransferKind(event.transfer_kind)].category
        except ValueError:
            category = event.transfer_kind
        cat_events[category] = cat_events.get(category, 0) + 1
        cat_bytes[category] = cat_bytes.get(category, 0) + event.bytes
        if event.cost_micros is not None:
            total_cost += event.cost_micros
            cat_cost[category] = cat_cost.get(category, Decimal(0)) + event.cost_micros
        elif event.direction != "ingress":
            unpriced += 1
            cat_unpriced[category] = cat_unpriced.get(category, 0) + 1
        if event.payer is Payer.USER and event.charge_micros is not None:
            total_charge += event.charge_micros
            cat_charge[category] = (
                cat_charge.get(category, Decimal(0)) + event.charge_micros
            )
    by_category = {
        category: TransferCategorySummary(
            events=cat_events[category],
            bytes=cat_bytes[category],
            estimated_cost_cents=transfer_charge_cents(
                cat_cost.get(category, Decimal(0))
            ),
            charged_cents=transfer_charge_cents(cat_charge.get(category, Decimal(0))),
            unpriced_events=cat_unpriced.get(category, 0),
        )
        for category in sorted(cat_events)
    }
    return TransferMonthSummary(
        estimated_cost_cents=transfer_charge_cents(total_cost),
        charged_cents=transfer_charge_cents(total_charge),
        billed_cents=billed_cents,
        unpriced_events=unpriced,
        by_category=by_category,
    )


async def organization_facts(
    session: AsyncSession,
    views: Iterable[AttemptView],
    *,
    extra_organization_ids: Iterable[str] = (),
) -> dict[str, OrganizationFacts]:
    """The organizations *views* and any transfer events belong to, by id."""
    ids = {
        view.attempt.organization_id for view in views if view.attempt.organization_id
    }
    ids.update(org_id for org_id in extra_organization_ids if org_id)
    if not ids:
        return {}
    # An attempt keeps its organization's id as text.
    key = sa.cast(Organization.organization_id, sa.Text)
    rows = await session.execute(
        sa.select(
            key, Organization.name, Organization.kind, Organization.created_by
        ).where(key.in_(ids))
    )
    return {
        organization_id: OrganizationFacts(name, kind.value, created_by)
        for organization_id, name, kind, created_by in rows.all()
    }


def user_paid(view: AttemptView) -> bool:
    """Margin is earned on a user's attempt that is still open or closed as theirs."""
    return bool(
        view.attempt.user_id and (view.close is None or view.close.payer is Payer.USER)
    )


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


def transfer_price_evidence(spec: TransferSku) -> sa.ColumnElement[bool]:
    """Whether a learnable bill line of *spec*'s service backs a `compute_prices` row:
    its day, SKU, SKU id and unit, and its region unless *spec* prices globally."""
    line = ComputeBillLine
    return sa.exists().where(
        line.usage_date == ComputePrice.effective_from,
        line.service == spec.service,
        line.sku == ComputePrice.sku,
        line.sku_id == ComputePrice.sku_id,
        line.sku_id != "",
        line.usage_unit == ComputePrice.unit,
        line.usage_amount > 0,
        line.cost_micros > 0,
        line.is_restatement.is_(sa.false()),
        *(
            (line.region.is_not_distinct_from(ComputePrice.region),)
            if spec.region is None
            else ()
        ),
    )


def _month_bounds(month: str) -> tuple[datetime, datetime]:
    """The month's first and next month's first instant, on the bill's day."""
    year, number = (int(part) for part in month.split("-"))
    start = datetime(year, number, 1, tzinfo=BILL_DAY)
    following = datetime(year + number // 12, number % 12 + 1, 1, tzinfo=BILL_DAY)
    return start, following


#: Bump when what `attempt_numbers` computes changes; worker start rewrites every row.
NUMBERS_VERSION = 1


async def attempt_views(
    session: AsyncSession, month: str, *, user_id: str | None = None
) -> list[AttemptView]:
    """Every attempt started in *month* (one user's when named), newest first, each
    with its stored numbers; an attempt with none stored is calculated here."""
    start, end = _month_bounds(month)
    where = [
        ComputeUsageAttempt.started_at >= start,
        ComputeUsageAttempt.started_at < end,
    ]
    if user_id is not None:
        where.append(ComputeUsageAttempt.user_id == user_id)
    stored = ComputeUsageAttemptNumbers
    rows = (
        await session.execute(
            sa.select(
                ComputeUsageAttempt.attempt_id,
                ComputeUsageAttempt.attempt_key,
                ComputeUsageAttempt.user_id,
                ComputeUsageAttempt.feature,
                ComputeUsageAttempt.lane,
                ComputeUsageAttempt.started_at,
                ComputeUsageAttempt.organization_id,
                ComputeUsageAttempt.subject_kind,
                ComputeUsageAttempt.subject_id,
                ComputeUsageAttempt.charge_micros_per_second,
                ComputeUsageClose.ended_at,
                ComputeUsageClose.payer,
                ComputeUsageClose.outcome,
                ComputeUsageClose.running_at,
                stored.version,
                stored.estimate_cents,
                stored.billed_cents,
                stored.allocated_cents,
                stored.parts,
            )
            .outerjoin(
                ComputeUsageClose,
                ComputeUsageClose.attempt_id == ComputeUsageAttempt.attempt_id,
            )
            .outerjoin(stored, stored.attempt_id == ComputeUsageAttempt.attempt_id)
            .where(*where)
            .order_by(
                ComputeUsageAttempt.started_at.desc(),
                ComputeUsageAttempt.attempt_key,
            )
        )
    ).all()
    if not rows:
        return []
    live = await attempt_numbers(
        session, [row.attempt_id for row in rows if row.version != NUMBERS_VERSION]
    )
    newest_day = await session.scalar(
        sa.select(sa.func.max(ComputeBillLine.usage_date))
    )
    views = []
    for row in rows:
        if row.version == NUMBERS_VERSION:
            numbers = _stored_numbers(row)
        else:
            numbers = live.get(row.attempt_id) or AttemptNumbers()
        close = (
            None
            if row.ended_at is None
            else CloseFacts(row.ended_at, row.payer, row.outcome, row.running_at)
        )
        attempt = AttemptFacts(
            row.attempt_id,
            row.attempt_key,
            row.user_id,
            row.feature,
            row.lane,
            row.started_at,
            row.organization_id,
            row.subject_kind,
            row.subject_id,
            row.charge_micros_per_second,
        )
        views.append(_view(attempt, close, numbers, newest_day))
    return views


def _stored_numbers(row: sa.Row[Any]) -> AttemptNumbers:
    """The numbers a stored row holds."""
    return AttemptNumbers(
        row.estimate_cents,
        row.billed_cents,
        row.allocated_cents,
        {
            part: PartCents(billed, allocated)
            for part, (billed, allocated) in row.parts.items()
        },
    )


async def attempt_numbers(
    session: AsyncSession, attempt_ids: Sequence[UUID]
) -> dict[UUID, AttemptNumbers]:
    """Each listed attempt's numbers summed from its amounts, allocated ones from each
    (service, day)'s latest run; an attempt with no amount is absent."""
    if not attempt_ids:
        return {}
    # One array parameter: asyncpg binds at most 32,767 parameters per query.
    chosen = ComputeUsageAmount.attempt_id == sa.any_(
        sa.literal(list(attempt_ids), sa.ARRAY(sa.Uuid))
    )
    days = (
        sa.select(
            ComputeUsageAmount.allocation_service, ComputeUsageAmount.allocation_date
        )
        .where(chosen, ComputeUsageAmount.kind == AmountKind.ALLOCATED)
        .distinct()
    )
    latest = _latest_runs(days=days)
    amounts = await session.execute(
        sa.select(
            ComputeUsageAmount.attempt_id,
            ComputeUsageAmount.kind,
            sa.func.sum(ComputeUsageAmount.cents),
            ComputeUsageAmount.part,
            ComputeBillLine.sku,
        )
        .outerjoin(
            ComputeBillLine, ComputeBillLine.line_id == ComputeUsageAmount.bill_line_id
        )
        .where(
            chosen,
            sa.or_(
                ComputeUsageAmount.kind != AmountKind.ALLOCATED,
                ComputeUsageAmount.allocation_run_id.in_(
                    sa.select(latest.c.allocation_run_id).where(latest.c.rank == 1)
                ),
            ),
        )
        .group_by(
            ComputeUsageAmount.attempt_id,
            ComputeUsageAmount.kind,
            ComputeUsageAmount.part,
            ComputeBillLine.sku,
        )
    )
    found: dict[UUID, AttemptNumbers] = {}
    for attempt_id, kind, cents, part, sku in amounts.tuples():
        numbers = found.setdefault(attempt_id, AttemptNumbers())
        if kind is AmountKind.ESTIMATE:
            numbers.estimate = int(cents)
            continue
        # An allocated row from before parts has none and reads as `other`: no attempt
        # had recorded a GPU when parts shipped (production, 2026-10-18), so none holds
        # GPU dollars, and an open month's next allocation pass rewrites it with parts.
        name = part or (_part_of(sku) if sku else OTHER_PART)
        cell = numbers.parts.setdefault(name, PartCents())
        if kind is AmountKind.ALLOCATED:
            numbers.allocated = (numbers.allocated or 0) + int(cents)
            cell.allocated = (cell.allocated or 0) + int(cents)
        else:
            numbers.billed = (numbers.billed or 0) + int(cents)
            cell.billed = (cell.billed or 0) + int(cents)
    return found


@cache
def _part_of(sku: str) -> str:
    """`pricing.part_of`, computed once per SKU instead of once per amount row."""
    # Review note: grouping still leaves 185,542 rows naming 226 SKUs on the local copy,
    # about 3.4 s of `part_of` calls a full pass saves.
    return part_of(sku)


def _allocation_filters(
    month: str | sa.ColumnElement[str] | None = None,
) -> list[sa.ColumnElement[bool]]:
    """The conditions picking the allocated amounts a month's lines rank: those booked
    into *month*, or every one when it is not named."""
    where = [ComputeUsageAmount.kind == AmountKind.ALLOCATED]
    if month is not None:
        where.append(ComputeUsageAmount.booked_month == month)
    return where


def _latest_runs(
    month: str | None = None, *, days: sa.Select[Any] | None = None
) -> sa.Subquery:
    """Allocation runs ranked newest first per (service, day), within *month* or the
    pairs *days* selects when named, in the worker's `_latest_split` order."""
    where = _allocation_filters(month)
    if days is not None:
        where.append(
            sa.tuple_(
                ComputeUsageAmount.allocation_service,
                ComputeUsageAmount.allocation_date,
            ).in_(days)
        )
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
    attempt: AttemptFacts,
    close: CloseFacts | None,
    numbers: AttemptNumbers,
    newest_day: date | None,
) -> AttemptView:
    """The attempt's three numbers, each a value or the state saying why not."""

    def number(found: int | None, missing: NumberState) -> Number:
        """*found*, else running while open, else *missing*."""
        if found is not None:
            return Number(found, NumberState.VALUE)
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
        number(numbers.estimate, NumberState.UNPRICED),
        number(numbers.billed, waiting)
        if per_run
        else Number(None, NumberState.NOT_BILLED_PER_RUN),
        number(numbers.allocated, waiting),
        numbers.parts,
        charge_cents(
            lane=attempt.lane,
            charge_micros_per_second=attempt.charge_micros_per_second,
            payer=close.payer if close is not None and attempt.user_id else None,
            started_at=attempt.started_at,
            running_at=close.running_at if close is not None else None,
            ended_at=close.ended_at if close is not None else None,
        ),
    )


async def attempt_rows(
    session: AsyncSession, attempt_ids: Sequence[UUID]
) -> dict[UUID, tuple[ComputeUsageAttempt, ComputeUsageClose | None]]:
    """The full attempt and close rows of the attempts one drill-down page shows."""
    if not attempt_ids:
        return {}
    # One array parameter: asyncpg binds at most 32,767 parameters per query.
    rows = await session.execute(
        sa.select(ComputeUsageAttempt, ComputeUsageClose)
        .outerjoin(
            ComputeUsageClose,
            ComputeUsageClose.attempt_id == ComputeUsageAttempt.attempt_id,
        )
        .where(
            ComputeUsageAttempt.attempt_id
            == sa.any_(sa.literal(list(attempt_ids), sa.ARRAY(sa.Uuid)))
        )
    )
    return {attempt.attempt_id: (attempt, close) for attempt, close in rows.tuples()}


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
    charged_cents: int = 0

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
        self.charged_cents += view.charge_cents or 0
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


def _pool_filters(
    start: date | sa.ColumnElement[date], end: date | sa.ColumnElement[date]
) -> list[sa.ColumnElement[bool]]:
    """The conditions picking the bill lines a Cloud Run jobs pool sums: run compute
    used from *start* up to *end*, whatever month each is booked into."""
    return [
        ComputeBillLine.service == LANE_SERVICE[CLOUD_RUN_LANE],
        ComputeBillLine.cost_class == CostClass.RUN_COMPUTE,
        ComputeBillLine.usage_date >= start,
        ComputeBillLine.usage_date < end,
    ]


async def cloud_run_pools(session: AsyncSession, month: str) -> dict[date, int]:
    """Each day of *month*'s Cloud Run jobs run-compute pool, in micro-dollars."""
    start, end = _month_bounds(month)
    pools = await session.execute(
        sa.select(ComputeBillLine.usage_date, sa.func.sum(ComputeBillLine.cost_micros))
        .where(*_pool_filters(start.date(), end.date()))
        .group_by(ComputeBillLine.usage_date)
    )
    return {day: int(micros or 0) for day, micros in pools.tuples()}


def cloud_run_days(
    pools: dict[date, int], views: Iterable[AttemptView]
) -> list[CloudRunDay]:
    """Each day with a Cloud Run jobs pool or an execution started on it."""
    found = {day: CloudRunDay(day, pool_micros=micros) for day, micros in pools.items()}
    for view in views:
        if view.attempt.lane != CLOUD_RUN_LANE:
            continue
        day = view.attempt.started_at.astimezone(BILL_DAY).date()
        row = found.setdefault(day, CloudRunDay(day))
        row.executions += 1
        row.unpriced += view.estimate.cents is None
        row.estimate_cents += view.estimate.cents or 0
    return sorted(found.values(), key=lambda row: row.day)


#: Bump when what `month_lines` or `cloud_run_pools` computes changes, so worker start
#: rewrites every stored month.
LINES_VERSION = 1


def lines_document(lines: MonthLines, pools: dict[date, int]) -> dict[str, Any]:
    """A month's lines and pools as its stored row holds them; the month and its newest
    usage day live only in the row's columns."""
    document = asdict(lines)
    del document["month"], document["latest_usage_date"]
    # A list, since JSONB reorders an object's keys and the services rank by cost.
    document["always_on_by_service"] = list(lines.always_on_by_service.items())
    document["cloud_run_pools"] = {
        day.isoformat(): micros for day, micros in pools.items()
    }
    return document


async def stored_month_lines(
    session: AsyncSession, month: str
) -> tuple[MonthLines, dict[date, int]]:
    """The month's stored lines and Cloud Run pools, calculated here when it has no row
    of the current version."""
    row = await session.scalar(
        sa.select(ComputeUsageMonthLines).where(ComputeUsageMonthLines.month == month)
    )
    # Review note: a row with an ask queued is still served; recalculating then would
    # put the 85 to 113 s read of 2026-11-14 back during every billing pass.
    if row is None or row.version != LINES_VERSION:
        return await month_lines(session, month), await cloud_run_pools(session, month)
    document = dict(row.lines)
    pools = {
        date.fromisoformat(day): micros
        for day, micros in document.pop("cloud_run_pools").items()
    }
    # A row written before these keys left the document still carries them.
    document.pop("month", None)
    document.pop("latest_usage_date", None)
    document["always_on_by_service"] = dict(document["always_on_by_service"])
    lines = MonthLines(row.month, latest_usage_date=row.latest_usage_date, **document)
    return lines, pools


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
    """Every month the books hold, newest first: (month, closed, newest usage day).
    A booked line, a Cloud Run pool, an allocation or an attempt each fills a month."""
    # A month with booked lines has a current row, or a stale row or ask read from the
    # books; one statement reads all three, so a pass between reads hides no month.
    stored = ComputeUsageMonthLines
    current = stored.version == LINES_VERSION
    pending = sa.union(
        sa.select(ComputeUsageMonthAsk.month),
        sa.select(stored.month).where(~current),
    ).subquery()
    # A current row with no newest usage day lists nothing, so its asked month is read
    # from the books: a first booked line waiting for its pass still lists the month.
    dated = sa.and_(current, stored.latest_usage_date.is_not(None))
    live = (
        sa.select(pending.c.month)
        .where(~sa.exists().where(stored.month == pending.c.month, dated))
        .subquery()
    )
    # A current row with no newest usage day held no booked line when stored, so it and
    # the live months need only the pool and allocation rows their pages also sum.
    undated = sa.select(stored.month).where(current, stored.latest_usage_date.is_(None))
    unread = sa.union(sa.select(live.c.month), undated).subquery()
    first = sa.func.to_date(unread.c.month, "YYYY-MM")
    # Review finding shown invalid: a live month is probed only while its ask waits; the
    # pass then stores it and it leaves `live`, so the steady cost is the undated rows'.
    filled = sa.or_(
        sa.exists().where(
            *_pool_filters(first, first + sa.literal_column("interval '1 month'"))
        ),
        sa.exists().where(*_allocation_filters(unread.c.month)),
    )
    listed = sa.union_all(
        sa.select(stored.month, stored.latest_usage_date).where(dated),
        sa.select(live.c.month, sa.func.max(ComputeBillLine.usage_date))
        .join(ComputeBillLine, ComputeBillLine.booked_month == live.c.month)
        .group_by(live.c.month),
        sa.select(unread.c.month, sa.cast(sa.null(), sa.Date)).where(filled),
    )
    found: dict[str, date | None] = {}
    for month, newest in (await session.execute(listed)).tuples():
        found[month] = found.get(month) or newest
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
    transferred = await session.scalars(
        sa.select(
            sa.func.to_char(
                sa.func.timezone(BILL_DAY.key, TransferUsageEvent.occurred_at),
                "YYYY-MM",
            )
        ).distinct()
    )
    for month in transferred:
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
