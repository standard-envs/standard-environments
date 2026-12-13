"""The prepaid launch gate: an enrolled prepaid organization with nothing left starts no
new work, and accepted work finishes (STA-741 decision 3, ADR-0046)."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Organization, OrganizationBilling
from ge_core.ports.identity import BillingPlan
from ge_core.ports.meter import CeilingDecision, SpendRefused

#: The amount stays out: a plain member may be refused but not read the balance.
REFUSAL = (
    "the organization this launch is billed to has no prepaid credit left; "
    "an owner must add credit before new work starts"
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
    if charges_from is None or charges_from > now or plan is not BillingPlan.PREPAID:
        return None
    return REFUSAL if available_cents <= 0 else None


async def require_prepaid_launch_balance(
    session: AsyncSession,
    *,
    user_id: str | None,
    organization_id: UUID | None = None,
    now: datetime | None = None,
) -> UUID | None:
    """Refuse with `SpendRefused` per `prepaid_refusal`, in one unlocked read of
    *organization_id*, else of the user's launch organization; return the one read."""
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
        return None
    reason = prepaid_refusal(
        charges_from=row.charges_from,
        plan=row.plan,
        available_cents=row.balance_cents,
        now=now or datetime.now(UTC),
    )
    if reason is not None:
        raise SpendRefused(
            CeilingDecision(allowed=False, estimated_usd=0.0, reason=reason)
        )
    return row.organization_id
