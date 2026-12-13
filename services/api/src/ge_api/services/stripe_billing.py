"""Fund prepaid organizations from settled Stripe Checkout payments."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import sqlalchemy as sa
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.identity import Organization
from ge_api.db.tables.ledger import LedgerEntry
from ge_api.db.tables.stripe_billing import (
    CheckoutStatus,
    StripeCheckoutSession,
    StripeLedgerEvent,
    StripeLedgerSource,
)
from ge_api.services.stripe_client import (
    StripeAdjustment,
    StripeCheckout,
    StripeClient,
    StripeObject,
    StripePaymentObject,
    StripeRefund,
    StripeUnavailable,
)
from ge_core.models.market import LedgerEntryKind

_PAID_EVENTS = {
    "checkout.session.completed",
    "checkout.session.async_payment_succeeded",
}
EXPIRED_EVENT = "checkout.session.expired"
STRIPE_EVENTS = _PAID_EVENTS | {
    EXPIRED_EVENT,
    "charge.refunded",
    "refund.updated",
    "charge.dispute.created",
}
_KINDS = {
    "checkout_session": LedgerEntryKind.TOP_UP,
    "refund": LedgerEntryKind.REFUND,
    "dispute": LedgerEntryKind.DISPUTE,
}


class CheckoutMismatch(ValueError):
    """Stripe's payment details differ from the stored checkout or adjustment."""


class _EventData(BaseModel):
    """The Stripe object carried by a snapshot webhook."""

    object: dict[str, object]


class StripeEvent(BaseModel):
    """The signed envelope shared by the subscribed Stripe events."""

    id: str
    type: str
    data: _EventData


async def ensure_stripe_customer(
    session: AsyncSession, stripe: StripeClient, organization_id: UUID
) -> str:
    """Save the first Stripe customer for the organization without locking over HTTP."""
    customer = sa.select(Organization.stripe_customer_id).where(
        Organization.organization_id == organization_id
    )
    existing = await session.scalar(customer)
    if existing is not None:
        return existing
    created = await stripe.create_customer(str(organization_id))
    saved = await session.scalar(
        sa.update(Organization)
        .where(
            Organization.organization_id == organization_id,
            Organization.stripe_customer_id.is_(None),
        )
        .values(stripe_customer_id=created)
        .returning(Organization.stripe_customer_id)
    )
    winner = saved or await session.scalar(customer)
    if winner is None:
        raise StripeUnavailable("Stripe customer could not be saved")
    await session.commit()
    return winner


async def start_checkout(
    session: AsyncSession,
    stripe: StripeClient,
    organization_id: UUID,
    user_id: str,
    amount: int,
    origin: str,
) -> tuple[str, str]:
    """Create an organization-bound Checkout and store it before returning its URL."""
    customer = await ensure_stripe_customer(session, stripe, organization_id)
    settings = f"{origin}/settings?section=charges&org={organization_id}"
    # The Settings top-up UI in PR 3b owns the return handler and its confirm call.
    success = f"{settings}&checkout=success&session_id={{CHECKOUT_SESSION_ID}}"
    checkout = await stripe.create_checkout(
        {
            "mode": "payment",
            "adaptive_pricing[enabled]": "false",
            "customer": customer,
            "client_reference_id": str(organization_id),
            "metadata[organization_id]": str(organization_id),
            "metadata[created_by]": user_id,
            "payment_intent_data[metadata][organization_id]": str(organization_id),
            "line_items[0][price_data][currency]": "usd",
            "line_items[0][price_data][unit_amount]": str(amount),
            "line_items[0][price_data][product_data][name]": "Compute credit top-up",
            "line_items[0][quantity]": "1",
            "success_url": success,
            "cancel_url": f"{settings}&checkout=cancelled",
        },
        key=f"create-checkout:{uuid4()}",
    )
    if not checkout.url:
        raise StripeUnavailable("Stripe checkout did not return a URL")
    session.add(
        StripeCheckoutSession(
            checkout_session_id=checkout.id,
            organization_id=organization_id,
            created_by=user_id,
            amount_usd_cents=amount,
            currency="usd",
            status="open",
        )
    )
    return checkout.id, checkout.url


async def _post(
    session: AsyncSession,
    local: StripeCheckoutSession,
    source: StripeLedgerSource,
    external_id: str,
    amount: int,
    event_id: str | None,
) -> UUID:
    """Post an economic object once while the matched Checkout row is locked."""
    existing = await session.get(StripeLedgerEvent, (source, external_id))
    if existing is not None:
        return existing.ledger_entry_id
    entry_id = uuid4()
    transaction_id = uuid5(
        NAMESPACE_URL, f"stripe:checkout:{local.checkout_session_id}"
    )
    organization = f"organization:{local.organization_id}"
    accounts = ("external:stripe", organization)
    debit, credit = accounts if source == "checkout_session" else accounts[::-1]
    await session.execute(
        sa.insert(LedgerEntry).values(
            entry_id=entry_id,
            kind=_KINDS[source],
            transaction_id=transaction_id,
            ref_type="stripe_checkout",
            ref_id=transaction_id,
            amount_usd_cents=amount,
            debit_account=debit,
            credit_account=credit,
        )
    )
    await session.execute(
        sa.insert(StripeLedgerEvent).values(
            source=source,
            external_id=external_id,
            stripe_event_id=event_id,
            organization_id=local.organization_id,
            ledger_entry_id=entry_id,
        )
    )
    return entry_id


async def _settle(
    session: AsyncSession,
    local: StripeCheckoutSession,
    customer: str | None,
    checkout: StripeCheckout,
    event_id: str | None,
) -> None:
    """Accept the stored organization, amount and currency once Stripe says paid."""
    if (
        checkout.id != local.checkout_session_id
        or checkout.mode != "payment"
        or checkout.currency != local.currency
        or checkout.amount_total != local.amount_usd_cents
        or not customer
        or checkout.customer != customer
        or checkout.metadata.get("organization_id") != str(local.organization_id)
    ):
        raise CheckoutMismatch("Stripe payment does not match this checkout")
    if local.status == "completed":
        return
    if checkout.payment_status != "paid":
        if checkout.status == "expired" and local.status == "open":
            local.status = "expired"
        return
    if not checkout.payment_intent:
        raise CheckoutMismatch("Paid Stripe checkout has no payment intent")
    local.ledger_entry_id = await _post(
        session,
        local,
        "checkout_session",
        checkout.id,
        local.amount_usd_cents,
        event_id,
    )
    local.payment_intent_id = checkout.payment_intent
    local.status = "completed"
    local.completed_at = datetime.now(UTC)


async def _locked_checkout(
    session: AsyncSession, checkout_id: str, organization_id: UUID | None = None
) -> tuple[StripeCheckoutSession, str | None] | None:
    """Lock just the checkout row, re-reading the state after a concurrent delivery."""
    query = (
        sa.select(StripeCheckoutSession, Organization.stripe_customer_id)
        .join(
            Organization,
            Organization.organization_id == StripeCheckoutSession.organization_id,
        )
        .where(StripeCheckoutSession.checkout_session_id == checkout_id)
        .with_for_update(of=StripeCheckoutSession)
    )
    if organization_id is not None:
        query = query.where(StripeCheckoutSession.organization_id == organization_id)
    row = (await session.execute(query)).one_or_none()
    return (row[0], row[1]) if row is not None else None


async def confirm_checkout(
    session: AsyncSession,
    stripe: StripeClient,
    checkout_id: str,
    *,
    organization_id: UUID | None = None,
    event_id: str | None = None,
) -> CheckoutStatus | None:
    """Confirm a stored checkout by owner redirect or by signed payment event."""
    local = sa.select(StripeCheckoutSession.status).where(
        StripeCheckoutSession.checkout_session_id == checkout_id
    )
    if organization_id is not None:
        local = local.where(StripeCheckoutSession.organization_id == organization_id)
    status = await session.scalar(local)
    if status is None or status == "completed":
        return status
    remote = await stripe.checkout(checkout_id)
    locked = await _locked_checkout(session, checkout_id, organization_id)
    if locked is None:
        return None
    row, customer = locked
    await _settle(session, row, customer, remote, event_id)
    return row.status


async def expire_checkout(session: AsyncSession, event: StripeEvent) -> None:
    """Record Stripe's expiry without reopening or expiring a fulfilled checkout."""
    checkout_id = StripeObject.model_validate(event.data.object).id
    await session.execute(
        sa.update(StripeCheckoutSession)
        .where(
            StripeCheckoutSession.checkout_session_id == checkout_id,
            StripeCheckoutSession.status == "open",
        )
        .values(status="expired")
    )


async def apply_stripe_event(
    session: AsyncSession, stripe: StripeClient, event: StripeEvent
) -> None:
    """Apply a payment or adjustment event without holding a row lock over HTTP."""
    data = event.data.object
    if event.type in _PAID_EVENTS:
        paid_checkout_id = StripeObject.model_validate(data).id
        await confirm_checkout(session, stripe, paid_checkout_id, event_id=event.id)
        return
    payment = StripePaymentObject.model_validate(data)
    if payment.payment_intent is None:
        return
    if (
        event.type == "refund.updated"
        and StripeRefund.model_validate(data).status != "succeeded"
    ):
        return

    checkout_id = await session.scalar(
        sa.select(StripeCheckoutSession.checkout_session_id).where(
            StripeCheckoutSession.payment_intent_id == payment.payment_intent
        )
    )
    remote = None
    if checkout_id is None:
        remote = await stripe.checkout_for_payment(payment.payment_intent)
        if remote is None:
            return
        checkout_id = await session.scalar(
            sa.select(StripeCheckoutSession.checkout_session_id).where(
                StripeCheckoutSession.checkout_session_id == remote.id
            )
        )
        if checkout_id is None:
            return

    source: StripeLedgerSource
    adjustments: list[StripeAdjustment]
    if event.type == "charge.dispute.created":
        source, adjustments = "dispute", [StripeAdjustment.model_validate(data)]
    elif event.type == "charge.refunded":
        source = "refund"
        adjustments = [
            refund
            for refund in await stripe.refunds(payment.id)
            if refund.status == "succeeded"
        ]
    else:
        source, adjustments = "refund", [StripeRefund.model_validate(data)]
    if not adjustments:
        return

    locked = await _locked_checkout(session, checkout_id)
    if locked is None:
        return
    row, customer = locked
    if remote is not None and row.status != "completed":
        await _settle(session, row, customer, remote, event.id)
    if row.status != "completed":
        raise StripeUnavailable("Stripe payment is not yet settled")
    for adjustment in adjustments:
        if (
            adjustment.payment_intent != row.payment_intent_id
            or adjustment.currency != row.currency
            or adjustment.amount <= 0
        ):
            raise CheckoutMismatch("Stripe adjustment does not match this payment")
        await _post(session, row, source, adjustment.id, adjustment.amount, event.id)
