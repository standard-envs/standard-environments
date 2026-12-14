"""The Stripe REST calls and signature format used by billing."""

from __future__ import annotations

import hashlib
import hmac
import time
from typing import TypeVar
from urllib.parse import quote

import httpx
from pydantic import BaseModel, Field

STRIPE_API = "https://api.stripe.com"
STRIPE_VERSION = "2025-12-15.clover"
_SIGNATURE_TOLERANCE_SECONDS = 300


class StripeUnavailable(RuntimeError):
    """Stripe is unconfigured, unreachable or returned an unusable response."""


class StripeObject(BaseModel):
    """The identifier shared by Stripe objects."""

    id: str


class StripeCheckout(StripeObject):
    """The Stripe Checkout fields used to verify and fulfill a top-up."""

    url: str | None = None
    mode: str
    status: str | None
    customer: str | None
    currency: str | None
    amount_total: int | None = Field(strict=True)
    payment_intent: str | None
    payment_status: str
    metadata: dict[str, str] = Field(default_factory=dict)


class StripePaymentObject(StripeObject):
    """An object associated with a Stripe PaymentIntent."""

    payment_intent: str | None


class StripeAdjustment(StripePaymentObject):
    """A refund or dispute amount in Stripe's currency minor units."""

    amount: int = Field(strict=True)
    currency: str


class StripeRefund(StripeAdjustment):
    """A refund with its current settlement status."""

    status: str | None


class _CheckoutPage(BaseModel):
    """Checkout Sessions returned for a single PaymentIntent."""

    data: list[StripeCheckout]


class _RefundPage(BaseModel):
    """One page of a charge's Stripe refunds."""

    data: list[StripeRefund]
    has_more: bool


_Response = TypeVar("_Response", bound=BaseModel)


def stripe_http(
    secret: str, *, transport: httpx.AsyncBaseTransport | None = None
) -> httpx.AsyncClient:
    """Open a request-scoped client pinned to the app's Stripe API contract."""
    return httpx.AsyncClient(
        base_url=STRIPE_API,
        transport=transport,
        headers={"Authorization": f"Bearer {secret}", "Stripe-Version": STRIPE_VERSION},
    )


class StripeClient:
    """Send only the Stripe operations prepaid billing needs."""

    def __init__(self, http: httpx.AsyncClient) -> None:
        """Use the caller's request-scoped HTTP client."""
        self._http = http

    async def _request(
        self,
        method: str,
        path: str,
        model: type[_Response],
        *,
        params: dict[str, str] | None = None,
        form: dict[str, str] | None = None,
        key: str | None = None,
    ) -> _Response:
        """Validate Stripe's response and keep provider details out of public errors."""
        headers = {"Idempotency-Key": key} if key is not None else None
        try:
            response = await self._http.request(
                method, path, params=params, data=form, headers=headers
            )
            response.raise_for_status()
            return model.model_validate(response.json())
        except (httpx.HTTPError, ValueError) as exc:
            raise StripeUnavailable("Stripe request failed") from exc

    async def create_customer(self, organization_id: str) -> str:
        """Use immutable metadata so concurrent requests agree on the same key."""
        customer = await self._request(
            "POST",
            "/v1/customers",
            StripeObject,
            form={"metadata[organization_id]": organization_id},
            key=f"create-customer:{organization_id}",
        )
        return customer.id

    async def create_meter_event(
        self,
        event_name: str,
        identifier: str,
        timestamp: int,
        customer: str,
        cents: int,
    ) -> None:
        """Submit one charge in whole USD cents and surface its HTTP outcome."""
        response = await self._http.post(
            "/v1/billing/meter_events",
            headers={"Idempotency-Key": f"stripe-meter:{identifier}"},
            data={
                "event_name": event_name,
                "identifier": identifier,
                "timestamp": str(timestamp),
                "payload[stripe_customer_id]": customer,
                "payload[value]": str(cents),
            },
        )
        response.raise_for_status()

    async def create_checkout(self, form: dict[str, str], key: str) -> StripeCheckout:
        """Create a hosted Checkout Session using server-supplied fields."""
        return await self._request(
            "POST", "/v1/checkout/sessions", StripeCheckout, form=form, key=key
        )

    async def checkout(self, checkout_id: str) -> StripeCheckout:
        """Retrieve the current payment state of a stored Checkout Session."""
        return await self._request(
            "GET",
            f"/v1/checkout/sessions/{quote(checkout_id, safe='')}",
            StripeCheckout,
        )

    async def checkout_for_payment(self, payment_intent: str) -> StripeCheckout | None:
        """Find the Checkout Session which created a PaymentIntent."""
        page = await self._request(
            "GET",
            "/v1/checkout/sessions",
            _CheckoutPage,
            params={"payment_intent": payment_intent},
        )
        return next(iter(page.data), None)

    async def refunds(self, charge_id: str) -> list[StripeRefund]:
        """Read every refund page before the database transaction takes a row lock."""
        refunds: list[StripeRefund] = []
        params = {"charge": charge_id}
        while True:
            page = await self._request("GET", "/v1/refunds", _RefundPage, params=params)
            refunds.extend(page.data)
            if not page.has_more:
                return refunds
            if not page.data or page.data[-1].id == params.get("starting_after"):
                raise StripeUnavailable("Stripe refund cursor did not advance")
            params["starting_after"] = page.data[-1].id


def signature_matches(
    secret: str, header: str, body: bytes, *, now: float | None = None
) -> bool:
    """Verify all v1 candidates against Stripe's timestamp and exact request bytes."""
    parts = [part.strip().partition("=") for part in header.split(",")]
    timestamps = [value for key, _, value in parts if key == "t"]
    if len(timestamps) != 1:
        return False
    timestamp = timestamps[0]
    if not timestamp.isascii() or not timestamp.isdecimal():
        return False
    try:
        age = (time.time() if now is None else now) - int(timestamp)
    except (OverflowError, ValueError):
        return False
    if abs(age) > _SIGNATURE_TOLERANCE_SECONDS:
        return False
    signed = timestamp.encode() + b"." + body
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest().encode()
    return any(
        hmac.compare_digest(expected, value.encode())
        for key, _, value in parts
        if key == "v1"
    )
