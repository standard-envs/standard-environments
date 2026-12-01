"""Give closed attempts their estimate and billed cents, and every attempt its share
of each day's run-compute pool (R7, R8; KTD9, KTD10, KTD11).

All three are append-only amount rows. Billed rows are idempotent on (attempt, bill
line). A day's split is one allocation run; a rerun appends a superseding run only
when the split it computes differs from the day's latest one, and readers take the
latest run per (service, day).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from ge_api.db.tables import (
    ComputeBillLine,
    ComputeMonthClose,
    ComputePrice,
    ComputeUsageAmount,
    ComputeUsageAttempt,
    ComputeUsageClose,
)
from ge_core.metering.cost_classes import CostClass
from ge_core.metering.payer import Payer
from ge_core.metering.pricing import (
    CLOUD_RUN_LANE,
    LANE_SERVICE,
    OTHER_PART,
    AttemptShape,
    PriceRow,
    estimate,
    estimate_from_rate,
    is_gpu_part,
    part_of,
    part_uses,
    service_for,
)
from ge_core.metering.usage import (
    BILL_DAY,
    IMPORT_LOCK,
    AmountKind,
    account_for,
    month_of,
    open_month,
)

#: Machine size for the daily split: one GiB counts as this share of a vCPU, from
#: each service's own unit prices (probe `2026-10-18-sku-units-by-region.txt`:
#: N2 RAM $0.004237 / core $0.03161; Cloud Run jobs memory $0.000002 / CPU $0.000018).
GIB_PER_VCPU = {"Compute Engine": Decimal("0.134"), "Cloud Run": Decimal("0.111")}


@dataclass(frozen=True, slots=True)
class _Attempt:
    """One attempt with what its close added, if it has closed."""

    row: ComputeUsageAttempt
    close: ComputeUsageClose | None

    @property
    def account(self) -> str:
        """Its ledger account: the close's payer, or the user's while still open; an
        attempt with no user (a platform job) is the platform's."""
        payer = self.close.payer if self.close is not None else Payer.USER
        if self.row.user_id is None:
            payer = Payer.PLATFORM
        return account_for(payer, self.row.user_id or "")

    @property
    def service(self) -> str:
        """The bill service its machine is billed under."""
        return service_for(self.row.lane)

    def running(self, now: datetime) -> tuple[datetime, datetime] | None:
        """When its machine ran: running to end, or start to now while open."""
        if self.close is None:
            return self.row.started_at, now
        if self.close.running_at is None:
            return None
        return self.close.running_at, self.close.ended_at

    def tracked_seconds(self) -> Decimal:
        """Seconds its closed machine ran; zero before close or when never started."""
        if self.close is None or self.close.running_at is None:
            return Decimal(0)
        seconds = (self.close.ended_at - self.close.running_at).total_seconds()
        return Decimal(str(max(seconds, 0.0)))


def split_cents(total: int, weights: Sequence[Decimal]) -> list[int]:
    """*total* cents in proportion to *weights*, summing to it exactly: floor each
    share, then one more cent to the largest remainders, earliest first on a tie."""
    whole = sum(weights)
    if not weights:
        return []
    if whole <= 0:
        weights, whole = [Decimal(1)] * len(weights), Decimal(len(weights))
    exact = [Decimal(total) * w / whole for w in weights]
    shares = [int(share // 1) for share in exact]
    order = sorted(range(len(exact)), key=lambda i: (-(exact[i] - shares[i]), i))
    for i in order[: total - sum(shares)]:
        shares[i] += 1
    return shares


def _cents(micros: int) -> int:
    """Micro-dollars as whole cents, half up."""
    return int((Decimal(micros) / 10_000).quantize(Decimal(1), rounding=ROUND_HALF_UP))


async def _closed_months(session: AsyncSession) -> set[str]:
    """Months the owner has closed; nothing more is booked into them."""
    return set(await session.scalars(sa.select(ComputeMonthClose.invoice_month)))


async def _attempts(
    session: AsyncSession, where: Iterable[sa.ColumnElement[bool]]
) -> list[_Attempt]:
    """Attempts matching *where*, with their closes, in attempt-key order."""
    rows = await session.execute(
        sa.select(ComputeUsageAttempt, ComputeUsageClose)
        .outerjoin(
            ComputeUsageClose,
            ComputeUsageClose.attempt_id == ComputeUsageAttempt.attempt_id,
        )
        .where(*where)
        .order_by(ComputeUsageAttempt.attempt_key)
    )
    return [_Attempt(attempt, close) for attempt, close in rows.tuples()]


def _shape(row: ComputeUsageAttempt) -> AttemptShape:
    """What *row* ran on, as the pricing rules read it."""
    return AttemptShape(
        lane=row.lane,
        machine_type=row.machine_type,
        region=row.region,
        provisioning_model=row.provisioning_model,
        vcpus=row.vcpus,
        memory_mib=row.memory_mib,
        boot_disk_gib=row.boot_disk_gib,
        gpu_type=row.gpu_type,
        gpu_count=row.gpu_count,
    )


async def write_estimates(session: AsyncSession) -> int:
    """Backfill estimates for closed attempts without one (pre-rate or priced late)."""
    # Review note: the same rows as `NOT IN`, because `attempt_id` is never NULL.
    estimated = sa.exists().where(
        ComputeUsageAmount.attempt_id == ComputeUsageAttempt.attempt_id,
        ComputeUsageAmount.kind == AmountKind.ESTIMATE,
    )
    pending = await _attempts(
        session,
        [ComputeUsageClose.attempt_id.is_not(None), ~estimated],
    )
    if not pending:
        return 0
    prices = (
        [
            PriceRow(
                p.price_id, p.sku, p.region, p.unit, p.unit_price, p.effective_from
            )
            # Oldest recorded first: `_price_for` gives a same-day tie to the later row.
            for p in await session.scalars(
                sa.select(ComputePrice).order_by(ComputePrice.recorded_at)
            )
        ]
        if any(a.row.cost_micros_per_second is None for a in pending)
        else []
    )
    closed = await _closed_months(session)
    amounts: list[dict[str, Any]] = []
    for attempt in pending:
        row = attempt.row
        if row.cost_micros_per_second is not None:
            cents = estimate_from_rate(
                row.lane,
                Decimal(row.cost_micros_per_second),
                attempt.tracked_seconds(),
            )
            price_ids: list[UUID] | None = None
        else:
            found = estimate(
                _shape(row),
                attempt.tracked_seconds(),
                prices,
                row.started_at.astimezone(BILL_DAY).date(),
            )
            if found is None:
                continue  # unpriced: the accuracy view lists it
            cents, price_ids = found.cents, list(found.price_ids)
        amounts.append(
            {
                "attempt_id": row.attempt_id,
                "kind": AmountKind.ESTIMATE,
                "account": attempt.account,
                "cents": cents,
                "booked_month": open_month(
                    month_of(row.started_at.astimezone(BILL_DAY)), closed
                ),
                "price_ids": price_ids,
            }
        )
    if not amounts:
        return 0
    added = await session.scalars(
        insert(ComputeUsageAmount)
        .on_conflict_do_nothing(
            index_elements=["attempt_id"],
            index_where=sa.text("kind = 'estimate'"),
        )
        .returning(ComputeUsageAmount.amount_id),
        amounts,
        execution_options={"render_nulls": True},
    )
    return len(added.all())


async def write_billed(session: AsyncSession) -> int:
    """Billed (or, for a restatement, adjustment) cents from each run-compute line
    not yet matched: its `batch-job-id` attempt exactly, else its job and phase's
    closed attempts split by tracked seconds (KTD9). A line waits while a matching
    attempt is still open; one whose job has no attempt stays unattributed."""
    # `NOT EXISTS` lets Postgres anti-join; it scans a `NOT IN` list again for each
    # row once the list outgrows `work_mem`. Review note: this needs no index on
    # `bill_line_id`, because a hash anti-join past `work_mem` splits into batches
    # (0.6 s over 212,000 matched lines) and never scans per row.
    matched = sa.exists().where(
        ComputeUsageAmount.bill_line_id == ComputeBillLine.line_id
    )
    unmatched = (
        ComputeBillLine.cost_class == CostClass.RUN_COMPUTE,
        sa.or_(
            ComputeBillLine.batch_job_id.is_not(None),
            ComputeBillLine.ge_job_id.is_not(None),
        ),
        ~matched,
    )
    lines = list(
        await session.scalars(
            sa.select(ComputeBillLine)
            .where(*unmatched)
            .order_by(ComputeBillLine.exported_at, ComputeBillLine.line_key)
        )
    )
    # Review note: `unmatched` runs again inside this read on purpose; the two reads
    # took 0.6 s and 1.5 s on production's 225,000 run-compute lines.
    attempts_of = await _line_attempts(session, unmatched)
    amounts: list[dict[str, Any]] = []
    for line in lines:
        attempts = attempts_of(line)
        if not attempts or any(a.close is None for a in attempts):
            continue
        part = part_of(line.sku)
        users = [a for a in attempts if part_uses(_shape(a.row)).get(part)]
        if is_gpu_part(part) and users:
            attempts = users  # a retry on another GPU model never wears this line
        tracked = [a.tracked_seconds() for a in attempts]
        whole = sum(tracked)
        ratios = (
            [t / whole for t in tracked]
            if whole > 0
            else [Decimal(1) / len(attempts)] * len(attempts)
        )
        kind = AmountKind.ADJUSTMENT if line.is_restatement else AmountKind.BILLED
        for attempt, ratio, cents in zip(
            attempts,
            ratios,
            _signed_split(_cents(line.cost_micros), tracked),
            strict=True,
        ):
            amounts.append(
                {
                    "attempt_id": attempt.row.attempt_id,
                    "kind": kind,
                    "account": attempt.account,
                    "cents": cents,
                    "booked_month": line.booked_month,
                    "bill_line_id": line.line_id,
                    "split_ratio": ratio if len(attempts) > 1 else None,
                }
            )
    if not amounts:
        return 0
    added = await session.scalars(
        insert(ComputeUsageAmount)
        .on_conflict_do_nothing()
        .returning(ComputeUsageAmount.amount_id),
        amounts,
        execution_options={"render_nulls": True},
    )
    return len(added.all())


def _signed_split(total: int, weights: Sequence[Decimal]) -> list[int]:
    """`split_cents` for a negative restatement too."""
    shares = split_cents(abs(total), weights)
    return shares if total >= 0 else [-share for share in shares]


async def _line_attempts(
    session: AsyncSession, unmatched: Iterable[sa.ColumnElement[bool]]
) -> Callable[[ComputeBillLine], list[_Attempt]]:
    """One read of every attempt the *unmatched* lines bill; the lookup gives a line its
    exact Batch job (or nobody), or a label-only line its job and phase."""
    lines = (
        sa.select(ComputeBillLine.batch_job_id, ComputeBillLine.ge_job_id)
        .where(*unmatched)
        .subquery()
    )
    billed = aliased(ComputeUsageAttempt)
    by_label = sa.and_(
        billed.subject_kind == "job", billed.subject_id == lines.c.ge_job_id
    )
    # One `IN` over a union of joins, which Postgres semi-joins; an `IN` under `OR`
    # runs again for each attempt once its list outgrows `work_mem`.
    found = await _attempts(
        session,
        [
            ComputeUsageAttempt.attempt_id.in_(
                sa.union(
                    sa.select(billed.attempt_id).join(
                        lines, billed.attempt_key == lines.c.batch_job_id
                    ),
                    sa.select(billed.attempt_id).join(lines, by_label),
                )
            )
        ],
    )
    exact = {attempt.row.attempt_key: attempt for attempt in found}
    labelled: dict[tuple[str, str | None], list[_Attempt]] = {}
    for attempt in found:
        if attempt.row.subject_kind == "job":
            key = (attempt.row.subject_id, attempt.row.phase)
            labelled.setdefault(key, []).append(attempt)

    def attempts_of(line: ComputeBillLine) -> list[_Attempt]:
        """The attempts *line* bills, in attempt-key order."""
        if line.batch_job_id:
            one = exact.get(line.batch_job_id)
            return [one] if one is not None else []
        if not line.ge_job_id:
            return []
        return labelled.get((line.ge_job_id, line.ge_phase), [])

    return attempts_of


def _day_bounds(day: date) -> tuple[datetime, datetime]:
    """The bill day's start and end as instants."""
    start = datetime.combine(day, datetime.min.time(), BILL_DAY)
    return start, start + timedelta(days=1)


async def allocate_day(
    session: AsyncSession, service: str, day: date, *, now: datetime
) -> bool:
    """Split one service's run-compute pool for *day* part by part (`part_of`), each by
    how long the attempts ran that part; whether a new run was written."""
    lines = await session.execute(
        sa.select(ComputeBillLine.sku, sa.func.sum(ComputeBillLine.cost_micros))
        .where(
            ComputeBillLine.cost_class == CostClass.RUN_COMPUTE,
            ComputeBillLine.service == service,
            ComputeBillLine.usage_date == day,
        )
        .group_by(ComputeBillLine.sku)
    )
    pools: dict[str, int] = {}
    for sku, micros in lines.tuples():
        part = part_of(sku)
        pools[part] = pools.get(part, 0) + int(micros or 0)
    start, end = _day_bounds(day)
    lane = ComputeUsageAttempt.lane == CLOUD_RUN_LANE
    ran = []
    for attempt in await _attempts(
        session,
        [
            ComputeUsageAttempt.started_at < end,
            sa.or_(
                ComputeUsageClose.attempt_id.is_(None),
                ComputeUsageClose.ended_at > start,
            ),
            lane if service == LANE_SERVICE[CLOUD_RUN_LANE] else sa.not_(lane),
        ],
    ):
        window = attempt.running(now)
        if window is None:
            continue
        seconds = (min(window[1], end) - max(window[0], start)).total_seconds()
        if seconds <= 0:
            continue
        row = attempt.row
        size = (row.vcpus or Decimal(0)) + Decimal(row.memory_mib or 0) / 1024 * (
            GIB_PER_VCPU[service]
        )
        ran.append((attempt, Decimal(str(seconds)), part_uses(_shape(row)), size))
    if not ran:
        return False
    # A restated part below zero nets against the day's other parts, scaling them down,
    # since an allocated share is never negative; a day that nets below zero splits $0.
    owed = -sum(micros for micros in pools.values() if micros < 0)
    billed = sum(micros for micros in pools.values() if micros > 0)
    if owed:
        kept = max(billed - owed, 0)
        pools = {p: m * kept // billed for p, m in pools.items() if m > 0} or {
            OTHER_PART: 0
        }
    shares: list[tuple[_Attempt, str, int, Decimal]] = []
    for part, micros in sorted(pools.items()):
        weights = [seconds * uses.get(part, Decimal(0)) for _, seconds, uses, _ in ran]
        if not sum(weights):  # a part nobody ran (or `other`) goes by machine size
            weights = [seconds * size for _, seconds, _, size in ran]
        if not sum(weights):  # no attempt recorded a size: by seconds alone
            weights = [seconds for _, seconds, _, _ in ran]
        whole = sum(weights)
        # Each part rounds to cents on its own, so a day's shares can differ from its
        # pool by a cent per part (review, 2026-10-18); the month close records that
        # difference as cent rounding, so the books still reconcile to the invoice.
        for (attempt, *_), weight, cents in zip(
            ran, weights, _signed_split(_cents(micros), weights), strict=True
        ):
            if weight:
                shares.append((attempt, part, cents, weight / whole))
    shared = {attempt.row.attempt_id for attempt, *_ in shares}
    for attempt, *_ in ran:  # ran but used no billed part: a $0.00 share, not missing
        if attempt.row.attempt_id not in shared:
            shares.append((attempt, OTHER_PART, 0, Decimal(0)))
    proposed = sorted(
        (attempt.row.attempt_id, attempt.account, part, cents)
        for attempt, part, cents, _ in shares
    )
    if proposed == await _latest_split(session, service, day):
        return False
    run_id = uuid4()
    closed = await _closed_months(session)
    for attempt, part, cents, ratio in shares:
        session.add(
            ComputeUsageAmount(
                attempt_id=attempt.row.attempt_id,
                kind=AmountKind.ALLOCATED,
                account=attempt.account,
                cents=cents,
                booked_month=open_month(month_of(day), closed),
                split_ratio=ratio,
                allocation_run_id=run_id,
                allocation_service=service,
                allocation_date=day,
                part=part,
            )
        )
    return True


async def _latest_split(
    session: AsyncSession, service: str, day: date
) -> list[tuple[UUID, str, str | None, int]]:
    """The (attempt, account, part, cents) rows of the day's latest allocation run."""
    latest = (
        sa.select(ComputeUsageAmount.allocation_run_id)
        .where(
            ComputeUsageAmount.kind == AmountKind.ALLOCATED,
            ComputeUsageAmount.allocation_service == service,
            ComputeUsageAmount.allocation_date == day,
        )
        .order_by(ComputeUsageAmount.recorded_at.desc())
        .limit(1)
        .scalar_subquery()
    )
    rows = await session.execute(
        sa.select(
            ComputeUsageAmount.attempt_id,
            ComputeUsageAmount.account,
            ComputeUsageAmount.part,
            ComputeUsageAmount.cents,
        ).where(ComputeUsageAmount.allocation_run_id == latest)
    )
    return sorted(rows.tuples())


async def _lock_books(session: AsyncSession) -> None:
    """Take the import lock a month close holds while it sums the month."""
    await session.execute(
        sa.select(sa.func.pg_advisory_xact_lock(sa.func.hashtext(IMPORT_LOCK)))
    )


async def allocate_usage(
    sessions: async_sessionmaker[AsyncSession], *, now: datetime
) -> int:
    """One pass over the books: estimates, billed matches, then every open day's
    split, each in its own transaction; the rows and runs written."""
    written = 0
    async with sessions() as session, session.begin():
        await _lock_books(session)
        written += await write_estimates(session)
    async with sessions() as session, session.begin():
        await _lock_books(session)
        written += await write_billed(session)
    async with sessions() as session:
        closed = await _closed_months(session)
        found = await session.execute(
            sa.select(ComputeBillLine.service, ComputeBillLine.usage_date)
            .where(ComputeBillLine.cost_class == CostClass.RUN_COMPUTE)
            .distinct()
            .order_by(ComputeBillLine.usage_date, ComputeBillLine.service)
        )
        days = [
            (service, day)
            for service, day in found.tuples()
            if month_of(day) not in closed and service in GIB_PER_VCPU
        ]
    for service, day in days:
        async with sessions() as session, session.begin():
            await _lock_books(session)
            written += int(await allocate_day(session, service, day, now=now))
    return written


__all__ = [
    "allocate_day",
    "allocate_usage",
    "split_cents",
    "write_billed",
    "write_estimates",
]
