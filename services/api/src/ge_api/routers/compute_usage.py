"""Compute usage: the owner reads each month's books and closes it (KTD14, KTD15)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status

from ge_api.db.tables import ComputeUsageAttempt, ComputeUsageClose
from ge_api.deps import ApiConfig, DbSession, FreshOwner, Owner
from ge_api.schemas import (
    ComputeAccuracyRead,
    ComputeAttemptRead,
    ComputeAttemptsRead,
    ComputeCloudRunDayRead,
    ComputeFeatureRead,
    ComputeGapRead,
    ComputeMarkupRead,
    ComputeMonthCloseRead,
    ComputeMonthLinesRead,
    ComputeMonthRead,
    ComputeMonthsRead,
    ComputeMonthSummaryRead,
    ComputeNumberRead,
    ComputeOrganizationRead,
    ComputeTotalsRead,
    ComputeUserMonthRead,
)
from ge_api.services.compute_usage import (
    MICROS_PER_CENT,
    PLATFORM_USER,
    AttemptView,
    InvoiceTotals,
    Markup,
    MonthAlreadyClosed,
    Number,
    OrganizationFacts,
    Totals,
    accuracy,
    attempt_page,
    attempt_rows,
    attempt_views,
    close_month,
    cloud_run_days,
    current_markup,
    month_close,
    month_ended,
    months,
    organization_facts,
    organization_of,
    stored_month_lines,
    totals_by,
    user_of,
    user_paid,
)
from ge_api.services.compute_usage_projection import attempt_document
from ge_core.adapters.billing_export import BillingExport, BillingExportError
from ge_core.metering.usage import BILL_DAY

router = APIRouter(prefix="/admin/compute-usage", tags=["admin"])

Month = Annotated[str, Path(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")]
#: Attempts per drill-down page.
PAGE_SIZE = 50


def get_now() -> datetime:
    """The current time, for whether a month has ended; tests pin it."""
    return datetime.now(UTC)


Now = Annotated[datetime, Depends(get_now)]


def get_invoice_totals(api: ApiConfig) -> InvoiceTotals | None:
    """Google's invoice totals from the export table; None when none is configured."""
    table = api.billing_export_table
    if not table:
        return None
    return BillingExport(project=table.split(".", 1)[0], table=table)


Invoices = Annotated[InvoiceTotals | None, Depends(get_invoice_totals)]


def _markup_read(markup: Markup | None) -> ComputeMarkupRead | None:
    """The markup row as read."""
    if markup is None:
        return None
    return ComputeMarkupRead(
        markup_id=markup.markup_id,
        multiplier=str(markup.multiplier),
        effective_from=markup.effective_from,
    )


def _priced(cents: int, markup: Markup | None) -> int | None:
    """*cents* at the markup, or None with no markup row."""
    return markup.price(cents) if markup is not None else None


def _totals(totals: Totals, markup: Markup | None) -> ComputeTotalsRead:
    """A group's totals with each number's price at the markup."""
    return ComputeTotalsRead(
        attempts=totals.attempts,
        estimate_cents=totals.estimate_cents,
        billed_cents=totals.billed_cents,
        allocated_cents=totals.allocated_cents,
        estimate_at_markup_cents=_priced(totals.estimate_cents, markup),
        billed_at_markup_cents=_priced(totals.billed_cents, markup),
        allocated_at_markup_cents=_priced(totals.allocated_cents, markup),
        running=totals.running,
        unpriced=totals.unpriced,
        pending_export=totals.pending_export,
        unmatched=totals.unmatched,
        gpu_billed_cents=totals.gpu_billed_cents,
        gpu_allocated_cents=totals.gpu_allocated_cents,
        charged_cents=totals.charged_cents,
    )


def _number(number: Number, markup: Markup | None) -> ComputeNumberRead:
    """One number with its price at the markup."""
    priced = None if number.cents is None else _priced(number.cents, markup)
    return ComputeNumberRead(
        cents=number.cents, at_markup_cents=priced, state=number.state.value
    )


async def _markup(session: DbSession) -> Markup | None:
    """The markup in effect today."""
    return await current_markup(session, datetime.now(UTC).astimezone(BILL_DAY).date())


@router.get("/months", response_model=ComputeMonthsRead)
async def read_months(
    principal: Owner, session: DbSession, now: Now
) -> ComputeMonthsRead:
    """Every month the books hold, marked open or closed and whether it has ended,
    and the current markup."""
    del principal
    return ComputeMonthsRead(
        months=[
            ComputeMonthSummaryRead(
                month=month,
                closed=closed,
                ended=month_ended(month, now),
                latest_usage_date=latest,
            )
            for month, closed, latest in await months(session)
        ],
        markup=_markup_read(await _markup(session)),
    )


@router.get("/months/{month}", response_model=ComputeMonthRead)
async def read_month(
    month: Month, principal: Owner, session: DbSession
) -> ComputeMonthRead:
    """The month's lines, its users' totals at the markup, the gap and any close."""
    del principal
    lines, _pools = await stored_month_lines(session, month)
    markup = await _markup(session)
    totals, paid = Totals(), Totals()
    for view in await attempt_views(session, month):
        totals.add(view)
        if user_paid(view):
            paid.add(view)

    def gap(cents: int) -> int | None:
        """Margin at the markup on *cents* of user cost, less always-on cost."""
        if markup is None:
            return None
        margin = markup.price(cents) - cents
        return margin * MICROS_PER_CENT - lines.always_on_micros

    close = await month_close(session, month)
    return ComputeMonthRead(
        lines=ComputeMonthLinesRead.model_validate(lines),
        totals=_totals(totals, markup),
        gap=ComputeGapRead(
            estimate_micros=gap(paid.estimate_cents),
            billed_micros=gap(paid.billed_cents),
            allocated_micros=gap(paid.allocated_cents),
        ),
        markup=_markup_read(markup),
        close=ComputeMonthCloseRead.model_validate(close) if close else None,
    )


def _within(
    views: Sequence[AttemptView], organization_id: str | None
) -> Sequence[AttemptView]:
    """*views*, or only one organization's when it is named."""
    if organization_id is None:
        return views
    return [view for view in views if organization_of(view) == organization_id]


@router.get(
    "/months/{month}/organizations", response_model=list[ComputeOrganizationRead]
)
async def read_organizations(
    month: Month, principal: Owner, session: DbSession
) -> list[ComputeOrganizationRead]:
    """Every organization with attempts started in the month, largest estimate first."""
    del principal
    markup = await _markup(session)
    views = await attempt_views(session, month)
    named = await organization_facts(session, views)
    rows = [
        ComputeOrganizationRead(
            organization_id=organization_id,
            **asdict(named.get(organization_id, OrganizationFacts())),
            **_totals(totals, markup).model_dump(),
        )
        for organization_id, totals in totals_by(views, organization_of).items()
    ]
    return sorted(rows, key=lambda row: (-row.estimate_cents, row.organization_id))


@router.get("/months/{month}/users", response_model=list[ComputeUserMonthRead])
async def read_users(
    month: Month,
    principal: Owner,
    session: DbSession,
    organization_id: str | None = None,
) -> list[ComputeUserMonthRead]:
    """Every user with attempts started in the month (under one organization when
    named), largest estimate first."""
    del principal
    markup = await _markup(session)
    views = _within(await attempt_views(session, month), organization_id)
    grouped = totals_by(views, user_of)
    rows = [
        ComputeUserMonthRead(user_id=user_id, **_totals(totals, markup).model_dump())
        for user_id, totals in grouped.items()
    ]
    return sorted(rows, key=lambda row: (-row.estimate_cents, row.user_id))


@router.get("/months/{month}/accuracy", response_model=list[ComputeAccuracyRead])
async def read_accuracy(
    month: Month, principal: Owner, session: DbSession
) -> list[ComputeAccuracyRead]:
    """Per lane, estimate against billed and against allocated."""
    del principal
    return [
        ComputeAccuracyRead.model_validate(row)
        for row in accuracy(await attempt_views(session, month))
    ]


@router.get(
    "/months/{month}/cloud-run-days", response_model=list[ComputeCloudRunDayRead]
)
async def read_cloud_run_days(
    month: Month, principal: Owner, session: DbSession
) -> list[ComputeCloudRunDayRead]:
    """Per day, the Cloud Run jobs pool beside the metered executions' estimates."""
    del principal
    _lines, pools = await stored_month_lines(session, month)
    views = await attempt_views(session, month)
    return [
        ComputeCloudRunDayRead.model_validate(row)
        for row in cloud_run_days(pools, views)
    ]


async def _user_views(
    session: DbSession, month: str, user_id: str, organization_id: str | None
) -> Sequence[AttemptView]:
    """One user-month's attempts, under one organization when named; `platform` names
    the jobs no user submitted."""
    if user_id != PLATFORM_USER:
        views = await attempt_views(session, month, user_id=user_id)
    else:
        every = await attempt_views(session, month)
        views = [view for view in every if view.attempt.user_id is None]
    return _within(views, organization_id)


@router.get(
    "/months/{month}/users/{user_id}/features",
    response_model=list[ComputeFeatureRead],
)
async def read_features(
    month: Month,
    user_id: str,
    principal: Owner,
    session: DbSession,
    organization_id: str | None = None,
) -> list[ComputeFeatureRead]:
    """A user-month's features, each with its totals."""
    del principal
    markup = await _markup(session)
    views = await _user_views(session, month, user_id, organization_id)
    grouped = totals_by(views, lambda view: view.attempt.feature)
    rows = [
        ComputeFeatureRead(feature=feature, **_totals(totals, markup).model_dump())
        for feature, totals in grouped.items()
    ]
    return sorted(rows, key=lambda row: (-row.estimate_cents, row.feature))


@router.get(
    "/months/{month}/users/{user_id}/attempts", response_model=ComputeAttemptsRead
)
async def read_attempts(
    month: Month,
    user_id: str,
    principal: Owner,
    session: DbSession,
    organization_id: str | None = None,
    feature: str | None = None,
    sort: Literal["started", "estimate", "billed", "outcome"] = "started",
    page: Annotated[int, Query(ge=1)] = 1,
) -> ComputeAttemptsRead:
    """A page of a user-month's attempts (one feature's when named), newest or
    largest first."""
    del principal
    markup = await _markup(session)
    views = await _user_views(session, month, user_id, organization_id)
    if feature is not None:
        views = [view for view in views if view.attempt.feature == feature]
    shown, total = attempt_page(views, sort=sort, page=page, page_size=PAGE_SIZE)
    rows = await attempt_rows(session, [view.attempt.attempt_id for view in shown])
    return ComputeAttemptsRead(
        attempts=[
            _attempt(view, *rows[view.attempt.attempt_id], markup) for view in shown
        ],
        page=page,
        page_size=PAGE_SIZE,
        total=total,
        sort=sort,
    )


def _attempt(
    view: AttemptView,
    attempt: ComputeUsageAttempt,
    close: ComputeUsageClose | None,
    markup: Markup | None,
) -> ComputeAttemptRead:
    """One attempt as the drill-down reads it, sharing the stored projection fields."""
    raw = attempt_document(view, attempt, close)
    return ComputeAttemptRead.model_validate(
        {
            **raw,
            "estimate": _number(view.estimate, markup),
            "billed": _number(view.billed, markup),
            "allocated": _number(view.allocated, markup),
        }
    )


@router.post(
    "/months/{month}/close",
    response_model=ComputeMonthCloseRead,
    status_code=status.HTTP_201_CREATED,
    responses={
        409: {"description": "The month is already closed, or has not ended"},
        502: {"description": "Google's invoice could not be read from the export"},
        503: {"description": "No billing export table is configured to total from"},
    },
)
async def close(
    month: Month,
    principal: FreshOwner,
    session: DbSession,
    invoices: Invoices,
    now: Now,
) -> ComputeMonthCloseRead:
    """Lock an ended month against Google's invoice; later restatements book later."""
    if not month_ended(month, now):
        raise HTTPException(status.HTTP_409_CONFLICT, f"{month} has not ended")
    if invoices is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "no billing export table is configured (GE_API_BILLING_EXPORT_TABLE)",
        )
    try:
        row = await close_month(
            session, month, closed_by=principal.user_id, invoice=invoices
        )
    except MonthAlreadyClosed as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except BillingExportError as exc:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, f"Google's invoice could not be read: {exc}"
        ) from exc
    return ComputeMonthCloseRead.model_validate(row)
