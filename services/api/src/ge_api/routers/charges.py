"""What an account is charged, and what a shared organization is, for its owners.
No field here may hold or hint at what a run cost us."""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.deps import DbSession, SessionUser
from ge_api.schemas import (
    ChargeRunRead,
    ChargeRunsRead,
    ChargesRead,
    ChargeTotalRead,
    InFlightChargesRead,
    InFlightRunChargeRead,
    OrganizationBalanceRead,
)
from ge_api.services.compute_charges import (
    InFlightSummary,
    charge_runs,
    charge_totals,
    in_flight_charges,
)
from ge_api.services.organizations import (
    OrganizationNotFound,
    OrganizationRefused,
    organization_balance,
    require_owner_to_read,
)

router = APIRouter(tags=["charges"])

#: Runs per page. Review (a cap with no incident): it drops no run, as the admins' 50
#: does not; the next page has the rest, and Zero's `limit` grows by the same 50.
PAGE_SIZE = 50
#: Month query pattern matching YYYY-MM.
_MONTH_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"

_OWNERS: dict[int | str, dict[str, Any]] = {
    403: {"description": "The caller does not own that shared organization"},
    404: {
        "description": "The caller is not in that organization, or it does not exist"
    },
}


async def _check_owner(
    session: AsyncSession, user_id: str, organization_id: UUID
) -> None:
    """404 for an organization the caller is not in, 403 for one they do not own."""
    try:
        await require_owner_to_read(session, user_id, organization_id)
    except OrganizationNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except OrganizationRefused as exc:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "only an owner of a shared organization can see its charges",
        ) from exc


# Review finding (document the balance in the in-app guide) shown invalid: no page or
# API key reads it yet, only a signed-in owner typing its URL, as with the /charges
# reads #3771 shipped until their page and guide section came together in #3789.
@router.get(
    "/organizations/{organization_id}/balance",
    responses={
        **_OWNERS,
        403: {"description": "A plain member, or the internal organization"},
    },
)
async def read_organization_balance(
    organization_id: UUID, session: DbSession, principal: SessionUser
) -> OrganizationBalanceRead:
    """A personal or shared organization's plan and balance, for its owners."""
    try:
        return await organization_balance(session, principal.user_id, organization_id)
    except OrganizationNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except OrganizationRefused as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc


def _total_read(row: Any, summary: InFlightSummary | None) -> ChargeTotalRead:
    """Build a total response row with live in-flight cents when active."""
    item = ChargeTotalRead.model_validate(row)
    if summary is None:
        return item
    key = (row.month, row.organization_id, row.user_id, row.feature)
    return item.model_copy(update={"in_flight_cents": summary.by_total_key.get(key, 0)})


def _run_read(row: Any, summary: InFlightSummary | None) -> ChargeRunRead:
    """Build a run response row with live in-flight cents when active."""
    item = ChargeRunRead.model_validate(row)
    if summary is None:
        return item
    key = (
        row.month,
        row.organization_id,
        row.user_id,
        row.feature,
        row.subject_kind,
        row.subject_id,
    )
    return item.model_copy(update={"in_flight_cents": summary.by_run.get(key, 0)})


@router.get("/charges")
async def read_charges(session: DbSession, principal: SessionUser) -> ChargesRead:
    """The caller's own charges by month, organization and kind of work."""
    totals = await charge_totals(session, user_id=principal.user_id)
    # Review note (PR 3956): read compute_usage_active whenever totals exist so lag in
    # row.running never hides live cents; do not synthesize rows absent from
    # compute_charge_totals (keeps REST/Zero parity; GET /charges/in-flight reads active
    # attempts directly).
    summary = (
        await in_flight_charges(session, user_id=principal.user_id) if totals else None
    )
    return ChargesRead(totals=[_total_read(row, summary) for row in totals])


@router.get("/organizations/{organization_id}/charges", responses=_OWNERS)
async def read_organization_charges(
    organization_id: UUID, session: DbSession, principal: SessionUser
) -> ChargesRead:
    """A shared organization's charges by month, person and kind of work."""
    await _check_owner(session, principal.user_id, organization_id)
    totals = await charge_totals(session, organization_id=organization_id)
    summary = (
        await in_flight_charges(session, organization_id=organization_id)
        if totals
        else None
    )
    return ChargesRead(totals=[_total_read(row, summary) for row in totals])


@router.get("/charges/in-flight", responses=_OWNERS)
async def read_in_flight_charges(
    session: DbSession,
    principal: SessionUser,
    organization_id: UUID | None = None,
    month: Annotated[str | None, Query(pattern=_MONTH_PATTERN)] = None,
) -> InFlightChargesRead:
    """Live in-flight cents for the caller's or owned organization's active runs."""
    if organization_id is not None:
        await _check_owner(session, principal.user_id, organization_id)
    summary = await in_flight_charges(
        session,
        user_id=principal.user_id if organization_id is None else None,
        organization_id=organization_id,
        month=month,
    )
    return InFlightChargesRead(
        as_of=summary.as_of,
        total_in_flight_cents=summary.total_in_flight_cents,
        by_feature_cents=summary.by_feature_cents,
        by_person_cents=summary.by_person_cents,
        by_run=[
            InFlightRunChargeRead(
                month=run_month,
                organization_id=org_id,
                user_id=uid,
                feature=feat,
                subject_kind=kind,
                subject_id=subject,
                in_flight_cents=cents,
            )
            for (run_month, org_id, uid, feat, kind, subject), cents in sorted(
                summary.by_run.items()
            )
        ],
    )


@router.get("/charges/runs", responses=_OWNERS)
async def read_charge_runs(
    month: Annotated[str, Query(pattern=_MONTH_PATTERN)],
    session: DbSession,
    principal: SessionUser,
    organization_id: UUID | None = None,
    user_id: str | None = None,
    feature: str | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
) -> ChargeRunsRead:
    """A month's runs, newest first: the caller's own, or a shared organization's for
    its owners, narrowed to one person's or one kind of work."""
    if organization_id is not None:
        await _check_owner(session, principal.user_id, organization_id)
    runs, total = await charge_runs(
        session,
        month,
        user_id=principal.user_id if organization_id is None else None,
        organization_id=organization_id,
        person=user_id,
        feature=feature,
        page=page,
        page_size=PAGE_SIZE,
    )
    summary = (
        await in_flight_charges(
            session,
            user_id=principal.user_id if organization_id is None else None,
            organization_id=organization_id,
            month=month,
        )
        if runs
        else None
    )
    return ChargeRunsRead(
        runs=[_run_read(row, summary) for row in runs],
        page=page,
        page_size=PAGE_SIZE,
        total=total,
    )
