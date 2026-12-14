"""Checkout access, settlement refusals and ledger directions without a database."""

import hashlib
import hmac
import json
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.stripe_billing import StripeCheckoutSession
from ge_api.deps import get_api_config, get_session, require_session
from ge_api.routers.stripe_billing import router
from ge_api.services.stripe_billing import (
    CheckoutMismatch,
    StripeEvent,
    _post,
    _settle,
    apply_stripe_event,
    confirm_checkout,
)
from ge_api.services.stripe_client import StripeCheckout, StripeClient, StripeRefund
from ge_api.settings import ApiSettings
from ge_core.models.market import LedgerEntryKind
from ge_core.ports.identity import OrganizationKind, OrganizationRole

ORG_ID = UUID("f374e545-346a-4522-a2b0-6e7567e75ca7")
CHECKOUT = f"/organizations/{ORG_ID}/billing/checkout"


def _api(session: AsyncSession, settings: ApiSettings) -> TestClient:
    """Mount just the real billing routes with controlled session dependencies."""
    app = FastAPI()
    app.include_router(router)

    def current_owner() -> SimpleNamespace:
        """Provide the authenticated caller before the real org authorization."""
        return SimpleNamespace(user_id="user_billing")

    def database() -> AsyncSession:
        """Use the database mock for the browser routes."""
        return session

    def config() -> ApiSettings:
        """Provide the requested local Stripe configuration."""
        return settings

    app.dependency_overrides.update(
        {
            require_session: current_owner,
            get_session: database,
            get_api_config: config,
        }
    )
    return TestClient(app)


@pytest.mark.parametrize("cents", [499, 500.5, "500", True])
def test_checkout_rejects_non_integer_or_small_amounts(cents: object) -> None:
    """Refuse invalid cents before any Stripe session can be created."""
    session = AsyncMock(spec=AsyncSession)
    client = _api(session, ApiSettings(_env_file=None))

    response = client.post(CHECKOUT, json={"amount_usd_cents": cents})

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "amount_usd_cents"]
    session.scalar.assert_not_awaited()


@pytest.mark.parametrize(
    ("kind", "role", "status"),
    [
        (OrganizationKind.PERSONAL, OrganizationRole.OWNER, 503),
        (OrganizationKind.SHARED, OrganizationRole.MEMBER, 403),
        (OrganizationKind.INTERNAL, OrganizationRole.OWNER, 403),
        (OrganizationKind.SHARED, None, 404),
    ],
)
def test_checkout_checks_billing_ownership_before_provider_config(
    kind: OrganizationKind, role: OrganizationRole | None, status: int
) -> None:
    """The real owner guard applies to create and redirect confirmation."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = [kind, role, kind, role]
    client = _api(session, ApiSettings(_env_file=None))

    assert client.post(CHECKOUT, json={"amount_usd_cents": 500}).status_code == status
    assert client.post(f"{CHECKOUT}/cs_test_known/confirm").status_code == status


def _checkout() -> StripeCheckoutSession:
    """A local open USD Checkout for a 500-cent purchase."""
    return StripeCheckoutSession(
        checkout_session_id="cs_test_credit",
        organization_id=ORG_ID,
        created_by="user_billing",
        amount_usd_cents=500,
        currency="usd",
        status="open",
    )


def _remote(**changes: object) -> StripeCheckout:
    """The corresponding Stripe payment, with the changed field under test."""
    fields: dict[str, object] = {
        "id": "cs_test_credit",
        "mode": "payment",
        "status": "complete",
        "customer": "cus_org",
        "currency": "usd",
        "amount_total": 500,
        "payment_intent": "pi_org",
        "payment_status": "paid",
        "metadata": {"organization_id": str(ORG_ID)},
    }
    return StripeCheckout.model_validate(fields | changes)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"customer": "cus_other"},
        {"metadata": {"organization_id": "other"}},
        {"amount_total": 501},
        {"currency": "eur"},
        {"mode": "setup"},
        {"payment_intent": None},
    ],
)
async def test_checkout_never_credits_a_mismatched_payment(
    changes: dict[str, object],
) -> None:
    """Money only moves for the expected paid checkout, customer and amount."""
    session = AsyncMock(spec=AsyncSession)
    local = _checkout()

    with pytest.raises(CheckoutMismatch):
        await _settle(session, local, "cus_org", _remote(**changes), "evt_payment")

    assert local.status == "open"
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_checkout_waits_for_async_payment() -> None:
    """A completed Stripe page with an unpaid intent leaves the local credit open."""
    session = AsyncMock(spec=AsyncSession)
    local = _checkout()
    await _settle(
        session, local, "cus_org", _remote(payment_status="unpaid"), "evt_pending"
    )

    assert local.status == "open"
    assert local.ledger_entry_id is None
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_partial_refund_is_a_distinct_entry_in_the_top_up_transaction() -> None:
    """An adjustment can coexist with the initial credit and stays deduplicated."""
    session = AsyncMock(spec=AsyncSession)
    local = _checkout()
    session.get.return_value = None
    await _settle(session, local, "cus_org", _remote(), "evt_payment")
    refund_id = await _post(session, local, "refund", "re_one", 150, "evt_refund")
    session.get.return_value = SimpleNamespace(ledger_entry_id=refund_id)
    assert (
        await _post(session, local, "refund", "re_one", 150, "evt_retry") == refund_id
    )

    statements = [
        call.args[0].compile().params for call in session.execute.await_args_list
    ]
    top_up, credit_key, refund, refund_key = statements
    assert top_up["kind"] is LedgerEntryKind.TOP_UP
    assert (top_up["debit_account"], top_up["credit_account"]) == (
        "external:stripe",
        f"organization:{ORG_ID}",
    )
    assert credit_key["external_id"] == "cs_test_credit"
    assert refund["kind"] is LedgerEntryKind.REFUND
    assert (refund["debit_account"], refund["credit_account"]) == (
        f"organization:{ORG_ID}",
        "external:stripe",
    )
    assert refund["amount_usd_cents"] == 150
    assert refund.get("reverses_entry_id") is None
    assert refund["transaction_id"] == top_up["transaction_id"]
    assert refund_key["external_id"] == "re_one"
    assert local.status == "completed"


def test_webhook_confirms_signature_before_opening_a_database_session() -> None:
    """Invalid and signed unrelated events never get a database connection."""
    client = _api(
        AsyncMock(spec=AsyncSession),
        ApiSettings(_env_file=None, stripe_webhook_secret="test-webhook-key"),
    )
    factory = MagicMock()
    client.app.state.sessionmaker = factory
    body = json.dumps(
        {"id": "evt_irrelevant", "type": "customer.created", "data": {"object": {}}}
    ).encode()
    timestamp = str(int(time.time()))
    signature = hmac.new(
        b"test-webhook-key", timestamp.encode() + b"." + body, hashlib.sha256
    ).hexdigest()
    header = {"Stripe-Signature": f"t={timestamp},v1={signature}"}

    assert (
        client.post("/stripe/webhook", content=body + b" ", headers=header).status_code
        == 401
    )
    assert (
        client.post("/stripe/webhook", content=body, headers=header).status_code == 200
    )
    assert "/stripe/webhook" not in client.app.openapi()["paths"]
    factory.assert_not_called()


def test_signed_dispute_inquiry_does_not_open_a_wallet_transaction() -> None:
    """An inquiry-only dispute delivery cannot move an organization's balance."""
    client = _api(
        AsyncMock(spec=AsyncSession),
        ApiSettings(_env_file=None, stripe_webhook_secret="test-webhook-key"),
    )
    factory = MagicMock()
    client.app.state.sessionmaker = factory
    body = json.dumps(
        {
            "id": "evt_inquiry",
            "type": "charge.dispute.created",
            "data": {
                "object": {
                    "id": "dp_inquiry",
                    "status": "warning_needs_response",
                    "payment_intent": "pi_org",
                    "amount": 500,
                    "currency": "usd",
                }
            },
        }
    ).encode()
    timestamp = str(int(time.time()))
    signature = hmac.new(
        b"test-webhook-key", timestamp.encode() + b"." + body, hashlib.sha256
    ).hexdigest()

    response = client.post(
        "/stripe/webhook",
        content=body,
        headers={"Stripe-Signature": f"t={timestamp},v1={signature}"},
    )
    assert response.status_code == 200
    factory.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event_type", "status"),
    [
        ("refund.failed", "failed"),
        ("refund.updated", "failed"),
        ("refund.updated", "canceled"),
        ("charge.refunded", "canceled"),
    ],
)
async def test_early_refund_failure_records_a_terminal_key_without_debit(
    event_type: str,
    status: str,
) -> None:
    """An unsuccessful refund is remembered even if its earlier debit never posted."""
    session = AsyncMock(spec=AsyncSession)
    local = _checkout()
    local.status = "completed"
    local.payment_intent_id = "pi_org"
    session.scalar.side_effect = ["cs_test_credit", None]
    session.get.return_value = None
    session.execute.return_value = MagicMock()
    session.execute.return_value.one_or_none.return_value = (local, "cus_org")
    stripe = AsyncMock(spec=StripeClient)
    refund = {
        "id": "re_early",
        "amount": 150,
        "status": status,
        "currency": "usd",
        "payment_intent": "pi_org",
    }
    payload = refund
    if event_type == "charge.refunded":
        payload = {"id": "ch_org", "payment_intent": "pi_org"}
        stripe.refunds.return_value = [StripeRefund.model_validate(refund)]
    event = StripeEvent.model_validate(
        {"id": "evt_terminal", "type": event_type, "data": {"object": payload}}
    )

    await apply_stripe_event(session, stripe, event)

    writes = [
        call.args[0].compile().params
        for call in session.execute.await_args_list
        if call.args[0].is_insert
    ]
    assert len(writes) == 1
    assert writes[0]["source"] == "refund_failed"
    assert writes[0]["external_id"] == "re_early"
    assert writes[0]["ledger_entry_id"] is None


@pytest.mark.asyncio
async def test_confirmation_releases_the_read_transaction_before_stripe() -> None:
    """The provider await uses no database transaction after the local lookup."""
    session = AsyncMock(spec=AsyncSession)
    active = False

    @asynccontextmanager
    async def begin():
        """Model the session's explicit transaction and release."""
        nonlocal active
        assert not active
        active = True
        try:
            yield
        finally:
            active = False

    async def read_status(_query):
        """A SELECT implicitly starts a transaction when left outside a scope."""
        nonlocal active
        active = True
        return "open"

    async def retrieve(_checkout_id):
        """Stripe I/O runs after the database connection becomes available."""
        assert not active
        return _remote(payment_status="unpaid")

    session.begin.side_effect = begin
    session.scalar.side_effect = read_status
    session.execute.return_value = MagicMock()
    session.execute.return_value.one_or_none.return_value = (_checkout(), "cus_org")
    stripe = AsyncMock(spec=StripeClient)
    stripe.checkout.side_effect = retrieve

    assert await confirm_checkout(session, stripe, "cs_test_credit") == "open"
    assert not active
