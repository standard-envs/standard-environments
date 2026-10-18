"""Compute usage: the owner reads each month's books and closes it (KTD14, KTD15)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, status

from ge_api.deps import ApiConfig, DbSession, Owner
from ge_api.schemas import ComputeMonthCloseRead, ComputeMonthLinesRead
from ge_api.services.compute_usage import (
    InvoiceTotals,
    MonthAlreadyClosed,
    close_month,
    month_lines,
)
from ge_core.adapters.billing_export import BillingExport

router = APIRouter(prefix="/admin/compute-usage", tags=["admin"])

Month = Annotated[str, Path(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")]


def get_invoice_totals(api: ApiConfig) -> InvoiceTotals | None:
    """Google's invoice totals from the export table; None when none is configured."""
    table = api.billing_export_table
    if not table:
        return None
    return BillingExport(project=table.split(".", 1)[0], table=table)


Invoices = Annotated[InvoiceTotals | None, Depends(get_invoice_totals)]


@router.get("/months/{month}", response_model=ComputeMonthLinesRead)
async def read_month(
    month: Month, principal: Owner, session: DbSession
) -> ComputeMonthLinesRead:
    """The month's cost lines and reconciling lines as they stand."""
    del principal
    return ComputeMonthLinesRead.model_validate(await month_lines(session, month))


@router.post(
    "/months/{month}/close",
    response_model=ComputeMonthCloseRead,
    status_code=status.HTTP_201_CREATED,
    responses={
        409: {"description": "The month is already closed"},
        503: {"description": "No billing export table is configured to total from"},
    },
)
async def close(
    month: Month, principal: Owner, session: DbSession, invoices: Invoices
) -> ComputeMonthCloseRead:
    """Lock the month against Google's invoice; later restatements book later."""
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
    return ComputeMonthCloseRead.model_validate(row)
