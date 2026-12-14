"""The prepaid launch gate: an enrolled prepaid organization with nothing left starts no
new work, and accepted work finishes (STA-741 decision 3, ADR-0046)."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Organization, OrganizationBilling
from ge_api.services.compute_charges import in_flight_charges
from ge_core.ports.identity import BillingPlan
from ge_core.ports.meter import CeilingDecision, SpendRefused

#: The amount stays out: a plain member may be refused but not read the balance.
REFUSAL = (
    "the organization this launch is billed to has no prepaid credit left; "
    "an owner must add credit before new work starts"
)


def enrolled_prepaid(
    *, charges_from: datetime | None, plan: BillingPlan | None, now: datetime
) -> bool:
    """Whether work launched at *now* is paid from the organization's prepaid credit."""
    return (
        charges_from is not None and charges_from <= now and plan is BillingPlan.PREPAID
    )


def prepaid_refusal(
    *,
    charges_from: datetime | None,
    plan: BillingPlan | None,
    available_cents: int,
    now: datetime,
) -> str | None:
    """Why the launch is refused, or None: only an organization enrolled by *now* on
    the prepaid plan with nothing available is refused."""
    if not enrolled_prepaid(charges_from=charges_from, plan=plan, now=now):
        return None
    # Review finding (Codex Security P2, reserve the fan-out's estimate) shown invalid:
    # running work is subtracted below as it accrues; holding estimates of work not yet
    # run is the hold STA-741 decision 3 declined (accepted work finishes, ADR-0046),
    # and Code rule 14 adds no unrequested refusal.
    return REFUSAL if available_cents <= 0 else None


async def require_prepaid_launch_balance(
    session: AsyncSession,
    *,
    user_id: str | None,
    organization_id: UUID | None = None,
    now: datetime | None = None,
) -> UUID | None:
    """Refuse per `prepaid_refusal`, reading *organization_id* or else the user's launch
    organization, unlocked; return the organization read, which the caller stores."""
    if organization_id is None and user_id is None:
        return None
    target = (
        sa.literal(organization_id, sa.Uuid)
        if organization_id is not None
        else sa.func.launch_organization(user_id)
    )
    row = (
        await session.execute(
            sa.select(
                Organization.organization_id,
                Organization.charges_from,
                OrganizationBilling.plan,
                OrganizationBilling.balance_cents,
            )
            .outerjoin(OrganizationBilling)
            .where(Organization.organization_id == target)
        )
    ).one_or_none()
    if row is None:
        return organization_id
    now = now or datetime.now(UTC)
    if not enrolled_prepaid(charges_from=row.charges_from, plan=row.plan, now=now):
        return row.organization_id
    # Running work counts as it accrues (STA-66 ruling, 2026-12-13); only launches from
    # enrollment on are debited, so only those are subtracted.
    in_flight = await in_flight_charges(
        session,
        organization_id=row.organization_id,
        launched_from=row.charges_from,
        now=now,
    )
    reason = prepaid_refusal(
        charges_from=row.charges_from,
        plan=row.plan,
        available_cents=row.balance_cents - in_flight.total_in_flight_cents,
        now=now,
    )
    if reason is not None:
        raise SpendRefused(
            CeilingDecision(allowed=False, estimated_usd=0.0, reason=reason)
        )
    return row.organization_id
