"""Books triggers append asks in the writing commit; this worker consumer rewrites the
asked rows with `attempt_numbers` and `month_lines`, the only calculators of either."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import (
    ComputeBillLine,
    ComputeUsageAmount,
    ComputeUsageAttempt,
    ComputeUsageAttemptNumbers,
    ComputeUsageAttemptView,
    ComputeUsageDayAsk,
    ComputeUsageMonthAsk,
    ComputeUsageMonthLines,
    ComputeUsageMonthView,
    ComputeUsageNumberAsk,
    ComputeUsageViewAsk,
    ComputeUsageViewState,
    TransferUsageEvent,
)
from ge_api.services.compute_charges import SpendAlert, sync_charges
from ge_api.services.compute_usage import (
    LINES_VERSION,
    NUMBERS_VERSION,
    AttemptNumbers,
    AttemptView,
    attempt_numbers,
    attempt_rows,
    attempt_views,
    cloud_run_pools,
    lines_document,
    month_close,
    month_lines,
    months,
    organization_facts,
    stored_month_lines,
    summarize_transfer_month,
    transfer_billed_cents,
    transfer_events_for_month,
)
from ge_api.services.compute_usage_projection import (
    attempt_fingerprint,
    attempt_view_rows,
    month_document,
    month_index,
)
from ge_api.services.user_permissions import OWNER_AUDIENCE_KEY
from ge_api.services.worker_wakes import wait_for_change, worker_wakes
from ge_core.metering.usage import BILL_DAY, AmountKind
from ge_core.ports.identity import OrganizationKind

logger = logging.getLogger(__name__)

#: The worker wake each new ask sends, on the channel every live change uses.
SUBJECT = "queue:compute-usage"
#: A failed pass's first retry waits this long, doubling with no ceiling (Code rule 12).
#: Review: "no row ends a long wait" was shown invalid: the next ask's notice does, and
#: production logs since 2026-10-28 show no 13 failed passes in a row (a wait over 1 h).
FIRST_BACKOFF_SECONDS = 1.0
#: Advisory lock class: one rewrite of the numbers, or of one month, at a time.
_LOCK_CLASS = 1526
_NUMBERS_LOCK = "numbers"
_VIEWS_LOCK = "views"
VIEWS_VERSION = 6
#: Derived from PostgreSQL v3 Bind's Int16 parameter limit (32,767) across 15 insert
#: columns; needed by the 2026-12-03 STA-225 10k-attempt backfill (140,000 params).
_ATTEMPT_VIEW_BATCH = 32_767 // 15


async def _locked(session: AsyncSession, key: str) -> bool:
    """Take *key*'s rewrite lock for this transaction; False when another holds it."""
    return bool(
        await session.scalar(
            sa.select(
                sa.func.pg_try_advisory_xact_lock(_LOCK_CLASS, sa.func.hashtext(key))
            )
        )
    )


async def _clear(
    session: AsyncSession,
    table: type[ComputeUsageNumberAsk]
    | type[ComputeUsageDayAsk]
    | type[ComputeUsageMonthAsk]
    | type[ComputeUsageViewAsk],
    asks: Sequence[int],
) -> None:
    """Delete the asks a pass answered, by id: one committed meanwhile stays."""
    await session.execute(
        sa.delete(table).where(
            table.ask_id == sa.any_(sa.literal(list(asks), sa.ARRAY(sa.BigInteger)))
        )
    )


def _row(attempt_id: UUID, numbers: AttemptNumbers) -> dict[str, object]:
    """The stored row for one attempt's numbers."""
    return {
        "attempt_id": attempt_id,
        "estimate_cents": numbers.estimate,
        "billed_cents": numbers.billed,
        "allocated_cents": numbers.allocated,
        "parts": {
            part: [cell.billed, cell.allocated] for part, cell in numbers.parts.items()
        },
        "version": NUMBERS_VERSION,
    }


async def store_numbers(session: AsyncSession) -> bool:
    """Rewrite asked attempts' numbers and those of every attempt an asked day's runs
    shared, in the caller's transaction; False when another worker holds them."""
    # Review note: one commit per pass keeps each ask's delete atomic with its row and
    # blocks no one: writers insert asks under new ids, readers skip this lock. A full
    # pass (12,693 attempts) took 37.7 s; a batch size would be a cap with no incident
    # behind it (Code rule 12), and worker connections set no statement timeout.
    if not await _locked(session, _NUMBERS_LOCK):
        return False
    asks = (
        await session.execute(
            sa.select(ComputeUsageNumberAsk.ask_id, ComputeUsageNumberAsk.attempt_id)
        )
    ).all()
    days = (
        await session.execute(
            sa.select(
                ComputeUsageDayAsk.ask_id,
                ComputeUsageDayAsk.allocation_service,
                ComputeUsageDayAsk.allocation_date,
            )
        )
    ).all()
    if not asks and not days:
        return True
    wanted = {attempt_id for _, attempt_id in asks}
    if days:
        pairs = sorted({(service, day) for _, service, day in days})
        wanted.update(
            await session.scalars(
                sa.select(ComputeUsageAmount.attempt_id)
                .where(
                    ComputeUsageAmount.kind == AmountKind.ALLOCATED,
                    sa.tuple_(
                        ComputeUsageAmount.allocation_service,
                        ComputeUsageAmount.allocation_date,
                    ).in_(pairs),
                )
                .distinct()
            )
        )
    ids = list(wanted)
    found = await attempt_numbers(session, ids)
    rows = [
        _row(attempt_id, found.get(attempt_id, AttemptNumbers())) for attempt_id in ids
    ]
    stmt = insert(ComputeUsageAttemptNumbers)
    columns = ("estimate_cents", "billed_cents", "allocated_cents", "parts", "version")
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[ComputeUsageAttemptNumbers.attempt_id],
            set_={
                **{name: stmt.excluded[name] for name in columns},
                "computed_at": sa.func.now(),
            },
        ),
        rows,
    )
    # Allocation can change older attempts too; ask for each rewritten attempt's month.
    started = sa.func.to_char(
        sa.func.timezone(BILL_DAY.key, ComputeUsageAttempt.started_at), "YYYY-MM"
    )
    await session.execute(
        sa.insert(ComputeUsageViewAsk).from_select(
            ["month"],
            sa.select(started)
            .where(
                ComputeUsageAttempt.attempt_id
                == sa.any_(sa.literal(ids, sa.ARRAY(sa.Uuid)))
            )
            .distinct(),
        )
    )
    await _clear(session, ComputeUsageNumberAsk, [ask_id for ask_id, _ in asks])
    await _clear(session, ComputeUsageDayAsk, [ask_id for ask_id, *_ in days])
    return True


async def store_month(session: AsyncSession, month: str) -> bool:
    """Rewrite *month*'s lines and clear its asks, in the caller's transaction; False
    when another worker holds the month."""
    # Review note: a worker that loses this lock or the numbers lock drops nothing: the
    # holder passes again, and `drain_asks` retries the loser, so a holder that exits
    # before its commit strands no ask.
    if not await _locked(session, month):
        return False
    asks = list(
        await session.scalars(
            sa.select(ComputeUsageMonthAsk.ask_id).where(
                ComputeUsageMonthAsk.month == month
            )
        )
    )
    lines = await month_lines(session, month)
    document = lines_document(lines, await cloud_run_pools(session, month))
    stmt = insert(ComputeUsageMonthLines).values(
        month=month,
        lines=document,
        latest_usage_date=lines.latest_usage_date,
        version=LINES_VERSION,
    )
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[ComputeUsageMonthLines.month],
            set_={
                "lines": stmt.excluded.lines,
                "latest_usage_date": stmt.excluded.latest_usage_date,
                "version": stmt.excluded.version,
                "computed_at": sa.func.now(),
            },
        )
    )
    # Keep this month's pending marker while the global watermark rebuild waits.
    await session.execute(
        sa.insert(ComputeUsageViewAsk), [{"month": month}, {"month": None}]
    )
    await _clear(session, ComputeUsageMonthAsk, asks)
    return True


async def _existing_attempt_fingerprints(
    session: AsyncSession, month: str
) -> dict[UUID, tuple[Any, ...]]:
    """Stored mutable fingerprints for *month* so unchanged attempts skip rebuild."""
    numbers = sa.cast(
        sa.func.jsonb_build_array(
            ComputeUsageAttemptView.document["estimate"],
            ComputeUsageAttemptView.document["billed"],
            ComputeUsageAttemptView.document["allocated"],
            ComputeUsageAttemptView.document["parts"],
        ),
        JSONB,
    )
    rows = (
        await session.execute(
            sa.select(
                ComputeUsageAttemptView.attempt_id,
                ComputeUsageAttemptView.user_id,
                ComputeUsageAttemptView.organization_id,
                ComputeUsageAttemptView.feature,
                ComputeUsageAttemptView.started_at_key,
                ComputeUsageAttemptView.outcome,
                ComputeUsageAttemptView.document["ended_at"].astext.is_not(None),
                ComputeUsageAttemptView.version,
                ComputeUsageAttemptView.owner_key,
                numbers,
            ).where(ComputeUsageAttemptView.month == month)
        )
    ).all()
    return {row[0]: tuple(row[1:]) for row in rows}


async def _sync_attempt_views(
    session: AsyncSession, month: str, month_views: Sequence[AttemptView]
) -> None:
    """Upsert only changed or new attempt rows for *month* and prune removed ones."""
    if not month_views:
        await session.execute(
            sa.delete(ComputeUsageAttemptView).where(
                ComputeUsageAttemptView.month == month
            )
        )
        return
    existing = await _existing_attempt_fingerprints(session, month)
    dirty_views = [
        view
        for view in month_views
        if existing.get(view.attempt.attempt_id)
        != attempt_fingerprint(
            view, version=VIEWS_VERSION, owner_key=OWNER_AUDIENCE_KEY
        )
    ]
    if dirty_views:
        rows = await attempt_rows(
            session, [view.attempt.attempt_id for view in dirty_views]
        )
        projected = attempt_view_rows(
            month,
            dirty_views,
            rows,
            version=VIEWS_VERSION,
            owner_key=OWNER_AUDIENCE_KEY,
        )
        for start in range(0, len(projected), _ATTEMPT_VIEW_BATCH):
            batch = projected[start : start + _ATTEMPT_VIEW_BATCH]
            stmt = insert(ComputeUsageAttemptView).values(batch)
            await session.execute(
                stmt.on_conflict_do_update(
                    index_elements=[ComputeUsageAttemptView.attempt_id],
                    set_={
                        "month": stmt.excluded.month,
                        "user_id": stmt.excluded.user_id,
                        "organization_id": stmt.excluded.organization_id,
                        "feature": stmt.excluded.feature,
                        "started_at_key": stmt.excluded.started_at_key,
                        "attempt_key": stmt.excluded.attempt_key,
                        "has_estimate": stmt.excluded.has_estimate,
                        "estimate_cents": stmt.excluded.estimate_cents,
                        "has_billed": stmt.excluded.has_billed,
                        "billed_cents": stmt.excluded.billed_cents,
                        "outcome": stmt.excluded.outcome,
                        "document": stmt.excluded.document,
                        "version": stmt.excluded.version,
                        "owner_key": stmt.excluded.owner_key,
                        "computed_at": sa.func.now(),
                    },
                    where=sa.or_(
                        ComputeUsageAttemptView.month != stmt.excluded.month,
                        ComputeUsageAttemptView.user_id != stmt.excluded.user_id,
                        ComputeUsageAttemptView.organization_id.is_distinct_from(
                            stmt.excluded.organization_id
                        ),
                        ComputeUsageAttemptView.feature != stmt.excluded.feature,
                        ComputeUsageAttemptView.started_at_key
                        != stmt.excluded.started_at_key,
                        ComputeUsageAttemptView.attempt_key
                        != stmt.excluded.attempt_key,
                        ComputeUsageAttemptView.has_estimate
                        != stmt.excluded.has_estimate,
                        ComputeUsageAttemptView.estimate_cents
                        != stmt.excluded.estimate_cents,
                        ComputeUsageAttemptView.has_billed != stmt.excluded.has_billed,
                        ComputeUsageAttemptView.billed_cents
                        != stmt.excluded.billed_cents,
                        ComputeUsageAttemptView.outcome != stmt.excluded.outcome,
                        ComputeUsageAttemptView.document.is_distinct_from(
                            stmt.excluded.document
                        ),
                        ComputeUsageAttemptView.version != stmt.excluded.version,
                        ComputeUsageAttemptView.owner_key != stmt.excluded.owner_key,
                    ),
                )
            )
    current_ids = {view.attempt.attempt_id for view in month_views}
    removed_ids = list(existing.keys() - current_ids)
    if removed_ids:
        await session.execute(
            sa.delete(ComputeUsageAttemptView).where(
                ComputeUsageAttemptView.month == month,
                ComputeUsageAttemptView.attempt_id
                == sa.any_(sa.literal(removed_ids, sa.ARRAY(sa.Uuid))),
            )
        )


async def store_views(
    session: AsyncSession, *, spend_alert_threshold_cents: int | None = None
) -> tuple[bool, list[SpendAlert]]:
    """Rebuild ready views and return whether all asks ran, with new alert records."""
    if not await _locked(session, _VIEWS_LOCK):
        return False, []
    asks = (
        await session.execute(
            sa.select(ComputeUsageViewAsk.ask_id, ComputeUsageViewAsk.month)
        )
    ).all()
    if not asks:
        return True, []
    # Read the asks after the index: a line that reached the index has a visible ask.
    index = await months(session)
    pending = set(await session.scalars(sa.select(ComputeUsageMonthAsk.month)))
    views = set(await session.scalars(sa.select(ComputeUsageMonthView.month)))
    listed = {month for month, _, _ in index}
    wanted = {month for _, month in asks if month is not None}
    if any(month is None for _, month in asks):
        wanted.update(listed | views)
    blocked = wanted & pending
    built = wanted - blocked
    alerts: list[SpendAlert] = []
    for month in sorted(built):
        lines, pools = await stored_month_lines(session, month)
        month_views = await attempt_views(session, month)
        month_transfers = await transfer_events_for_month(session, month)
        transfer_summary = summarize_transfer_month(
            month_transfers, billed_cents=await transfer_billed_cents(session, month)
        )
        transfer_orgs = {
            event.organization_id for event in month_transfers if event.organization_id
        }
        organizations = (
            await organization_facts(
                session, month_views, extra_organization_ids=transfer_orgs
            )
            if transfer_orgs
            else await organization_facts(session, month_views)
        )
        document = month_document(
            lines,
            pools,
            month_views,
            await month_close(session, month),
            # Organization rows are only ever inserted, so these copies cannot go stale.
            organizations,
            transfer=transfer_summary,
        )
        stmt = insert(ComputeUsageMonthView).values(
            month=month,
            listed=month in listed,
            document=document,
            version=VIEWS_VERSION,
            owner_key=OWNER_AUDIENCE_KEY,
        )
        await session.execute(
            stmt.on_conflict_do_update(
                index_elements=[ComputeUsageMonthView.month],
                set_={
                    "listed": stmt.excluded.listed,
                    "document": stmt.excluded.document,
                    "version": stmt.excluded.version,
                    "owner_key": stmt.excluded.owner_key,
                    "computed_at": sa.func.now(),
                },
            )
        )
        await _sync_attempt_views(session, month, month_views)
        alerts.extend(
            await sync_charges(
                session,
                month,
                month_views,
                transfer_events=month_transfers,
                spend_alert_threshold_cents=spend_alert_threshold_cents,
                excluded_organizations={
                    organization_id
                    for organization_id, facts in organizations.items()
                    if facts.kind == OrganizationKind.INTERNAL
                },
            )
        )
    # A pending month's stored lines are still stale. Keep its asks, including a
    # global ask that covers it, until its own month pass commits.
    answered = [
        ask_id
        for ask_id, month in asks
        if (month is None and not blocked)
        or (month is not None and month not in blocked)
    ]
    await _clear(session, ComputeUsageViewAsk, answered)
    # A listed month can show its previous document for one pass. The next wake
    # rewrites asks this read missed, and a lost views lock retries on backoff.
    if not (listed & pending) and listed <= views | built:
        await session.execute(
            sa.update(ComputeUsageViewState)
            .where(ComputeUsageViewState.id == "months")
            .values(ready=True, month_index=month_index(index))
        )
    return not blocked, alerts


async def drain_asks(
    factory: async_sessionmaker[AsyncSession],
    *,
    spend_alert_threshold_cents: int | None = None,
) -> bool:
    """Answer every ask once, the numbers in one commit and each month in its own; True
    when a pass failed or met a held lock, leaving its asks for the retry."""
    failed = False
    numbers_ready = False
    try:
        async with factory() as session, session.begin():
            numbers_ready = await store_numbers(session)
            failed = not numbers_ready
    except Exception:  # noqa: BLE001 -- the months must not wait on the numbers
        logger.exception("compute usage numbers pass failed")
        numbers_ready = False
        failed = True
    async with factory() as session:
        asked = list(
            await session.scalars(sa.select(ComputeUsageMonthAsk.month).distinct())
        )
    for month in asked:
        try:
            async with factory() as session, session.begin():
                failed |= not await store_month(session, month)
        except Exception:  # noqa: BLE001 -- one month must not hold up the others
            logger.exception("compute usage month pass failed month=%s", month)
            failed = True
    if numbers_ready:
        try:
            async with factory() as session, session.begin():
                views_ready, alerts = await store_views(
                    session, spend_alert_threshold_cents=spend_alert_threshold_cents
                )
        except Exception:  # noqa: BLE001 -- failed views leave their asks for retry
            logger.exception("compute usage view pass failed")
            failed = True
        else:
            failed |= not views_ready
            for alert in alerts:
                logger.warning(
                    "org spend threshold crossed month=%s organization=%s "
                    "charged=%d threshold=%d",
                    alert.month,
                    alert.organization_id,
                    alert.charged_cents,
                    alert.threshold_cents,
                )
    return failed


async def ask_for_stale_rows(factory: async_sessionmaker[AsyncSession]) -> None:
    """Ask for every attempt and month with no stored row or one of an older version,
    unless an ask for it is already queued."""
    numbers = ComputeUsageAttemptNumbers
    lines = ComputeUsageMonthLines
    stale_numbers = (
        sa.select(ComputeUsageAttempt.attempt_id)
        .outerjoin(numbers, numbers.attempt_id == ComputeUsageAttempt.attempt_id)
        .where(
            sa.or_(numbers.attempt_id.is_(None), numbers.version != NUMBERS_VERSION),
            ~sa.exists().where(
                ComputeUsageNumberAsk.attempt_id == ComputeUsageAttempt.attempt_id
            ),
        )
    )
    started = sa.func.to_char(
        sa.func.timezone(BILL_DAY.key, ComputeUsageAttempt.started_at), "YYYY-MM"
    )
    transferred = sa.func.to_char(
        sa.func.timezone(BILL_DAY.key, TransferUsageEvent.occurred_at), "YYYY-MM"
    )
    every = sa.union(
        sa.select(ComputeBillLine.booked_month.label("month")),
        sa.select(sa.func.to_char(ComputeBillLine.usage_date, "YYYY-MM")),
        sa.select(ComputeUsageAmount.booked_month).where(
            ComputeUsageAmount.kind == AmountKind.ALLOCATED
        ),
        sa.select(started),
        sa.select(transferred),
    ).subquery()
    stale_months = (
        sa.select(every.c.month)
        .outerjoin(lines, lines.month == every.c.month)
        .where(
            sa.or_(lines.month.is_(None), lines.version != LINES_VERSION),
            ~sa.exists().where(ComputeUsageMonthAsk.month == every.c.month),
        )
    )
    views = ComputeUsageMonthView
    stale_views = (
        sa.select(every.c.month)
        .outerjoin(views, views.month == every.c.month)
        .where(
            sa.or_(
                views.month.is_(None),
                views.version != VIEWS_VERSION,
                sa.exists().where(
                    ComputeUsageAttemptView.month == every.c.month,
                    ComputeUsageAttemptView.version != VIEWS_VERSION,
                ),
            ),
            ~sa.exists().where(ComputeUsageViewAsk.month == every.c.month),
        )
    )
    async with factory() as session, session.begin():
        await session.execute(
            sa.insert(ComputeUsageNumberAsk).from_select(["attempt_id"], stale_numbers)
        )
        await session.execute(
            sa.insert(ComputeUsageMonthAsk).from_select(["month"], stale_months)
        )
        await session.execute(
            sa.insert(ComputeUsageViewAsk).from_select(["month"], stale_views)
        )


async def compute_usage_stored(
    factory: async_sessionmaker[AsyncSession],
    stop: asyncio.Event,
    *,
    spend_alert_threshold_cents: int | None = None,
) -> None:
    """Serve each ask as it commits; asks outstanding at start or after a reconnect are
    drained with no new event, and an empty queue holds no session or timer."""
    backoff = FIRST_BACKOFF_SECONDS
    started = False
    with worker_wakes.subscription([SUBJECT]) as changed:
        while not stop.is_set():
            changed.clear()
            delay = None
            if worker_wakes.available:
                try:
                    if not started:
                        await ask_for_stale_rows(factory)
                        started = True
                    if await drain_asks(
                        factory, spend_alert_threshold_cents=spend_alert_threshold_cents
                    ):
                        delay, backoff = backoff, backoff * 2
                    else:
                        backoff = FIRST_BACKOFF_SECONDS
                except Exception:  # noqa: BLE001 -- retry a failed database operation
                    logger.exception("compute usage ask queue unavailable")
                    delay, backoff = backoff, backoff * 2
            # polling-allowed: retry a failed pass's backoff only
            await wait_for_change(changed, stop, delay)
