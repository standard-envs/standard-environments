"""Fund prepaid organizations from settled Stripe Checkout payments."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import sqlalchemy as sa
from pydantic import BaseModel
from sqlalchemy.dialects.postgresql import insert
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
_REFUND_EVENTS = {"refund.updated", "refund.failed"}
_REFUND_SOURCES: dict[str | None, StripeLedgerSource] = {
    "succeeded": "refund",
    "failed": "refund_failed",
    "canceled": "refund_failed",
}
_DISPUTE_WITHDRAWN = "charge.dispute.funds_withdrawn"
# Review finding (automatic dispute reinstatement) declined under ADR-0045 and
# the STA-741 payment policy. Dispute credit restoration remains manual.
STRIPE_EVENTS = (
    _PAID_EVENTS
    | _REFUND_EVENTS
    | {
        EXPIRED_EVENT,
        "charge.refunded",
        _DISPUTE_WITHDRAWN,
    }
)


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
    async with session.begin():
        existing = await session.scalar(customer)
    if existing is not None:
        return existing
    created = await stripe.create_customer(str(organization_id))
    async with session.begin():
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
    # Review (STA-1061 1.1), shown invalid: a build offering Settings → Charges confirms
    # there; this repository has no such page, and these links leave in slice 1.5.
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
    async with session.begin():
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


async def _mirror_refund(session: AsyncSession, refund_id: str) -> UUID | None:
    """Mirror the posted refund if it exists and has no earlier correction."""
    original = (
        sa.select(
            LedgerEntry.kind,
            LedgerEntry.amount_usd_cents,
            LedgerEntry.credit_account.label("debit_account"),
            LedgerEntry.debit_account.label("credit_account"),
            LedgerEntry.transaction_id,
            LedgerEntry.ref_type,
            LedgerEntry.ref_id,
            LedgerEntry.entry_id.label("reverses_entry_id"),
        )
        .join(
            StripeLedgerEvent, StripeLedgerEvent.ledger_entry_id == LedgerEntry.entry_id
        )
        .where(
            StripeLedgerEvent.source == "refund",
            StripeLedgerEvent.external_id == refund_id,
        )
    )
    return await session.scalar(
        insert(LedgerEntry)
        .from_select(original.selected_columns.keys(), original)
        .on_conflict_do_nothing(
            index_elements=[LedgerEntry.reverses_entry_id],
            index_where=LedgerEntry.reverses_entry_id.is_not(None),
        )
        .returning(LedgerEntry.entry_id)
    )


async def _post(
    session: AsyncSession,
    local: StripeCheckoutSession,
    source: StripeLedgerSource,
    external_id: str,
    amount: int,
    event_id: str | None,
) -> UUID | None:
    """Post an economic object once while the matched Checkout row is locked."""
    existing = await session.get(StripeLedgerEvent, (source, external_id))
    if existing is not None:
        return existing.ledger_entry_id
    if source == "refund":
        failed = await session.get(StripeLedgerEvent, ("refund_failed", external_id))
        if failed is not None:
            return None
    if source == "refund_failed":
        entry_id = await _mirror_refund(session, external_id)
    else:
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
                kind=LedgerEntryKind.TOP_UP
                if source == "checkout_session"
                else LedgerEntryKind(source),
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
    async with session.begin():
        status = await session.scalar(local)
    if status is None or status == "completed":
        return status
    remote = await stripe.checkout(checkout_id)
    async with session.begin():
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
    intent = payment.payment_intent
    if intent is None:
        return
    refund = StripeRefund.model_validate(data) if event.type in _REFUND_EVENTS else None
    if refund is not None and refund.status not in _REFUND_SOURCES:
        return

    local = sa.select(StripeCheckoutSession.checkout_session_id)
    async with session.begin():
        checkout_id = await session.scalar(
            local.where(StripeCheckoutSession.payment_intent_id == intent)
        )
    remote = None
    if checkout_id is None:
        remote = await stripe.checkout_for_payment(intent)
        if remote is None:
            return
        async with session.begin():
            checkout_id = await session.scalar(
                local.where(StripeCheckoutSession.checkout_session_id == remote.id)
            )
        if checkout_id is None:
            return

    adjustments: list[tuple[StripeLedgerSource, StripeAdjustment]]
    if event.type == _DISPUTE_WITHDRAWN:
        adjustments = [("dispute", StripeAdjustment.model_validate(data))]
    else:
        refunds = [refund] if refund is not None else await stripe.refunds(payment.id)
        adjustments = [
            (_REFUND_SOURCES[item.status], item)
            for item in refunds
            if item.status in _REFUND_SOURCES
        ]
    if not adjustments:
        return

    async with session.begin():
        locked = await _locked_checkout(session, checkout_id)
        if locked is None:
            return
        row, customer = locked
        if remote is not None and row.status != "completed":
            await _settle(session, row, customer, remote, event.id)
        if row.status != "completed":
            raise StripeUnavailable("Stripe payment is not yet settled")
        for source, adjustment in adjustments:
            if (
                adjustment.payment_intent != row.payment_intent_id
                or adjustment.currency != row.currency
                or adjustment.amount <= 0
            ):
                raise CheckoutMismatch("Stripe adjustment does not match this payment")
            await _post(
                session, row, source, adjustment.id, adjustment.amount, event.id
            )
