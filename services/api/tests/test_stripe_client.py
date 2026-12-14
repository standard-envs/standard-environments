"""Stripe requests and exact-byte webhook authentication."""

import hashlib
import hmac
from urllib.parse import parse_qs

import httpx
import pytest

from ge_api.services.stripe_client import StripeClient, signature_matches, stripe_http


@pytest.mark.parametrize("reverse", [False, True])
def test_accepts_each_v1_candidate_over_exact_bytes(reverse: bool) -> None:
    """Either rotated signature can verify without reserializing the payload."""
    body = b'{\n "type": "checkout.session.completed"\n}'
    timestamp = 1_700_000_000
    valid = hmac.new(
        b"test-signing-key", str(timestamp).encode() + b"." + body, hashlib.sha256
    ).hexdigest()
    candidates = [f"v1={valid}", f"v1={'0' * 64}"]
    if reverse:
        candidates.reverse()
    header = ",".join([f"t={timestamp}", *candidates, f"v0={valid}"])

    assert signature_matches("test-signing-key", header, body, now=timestamp + 300)
    assert not signature_matches("test-signing-key", header, body + b" ", now=timestamp)
    assert not signature_matches("test-signing-key", header, body, now=timestamp + 301)
    assert not signature_matches("test-signing-key", header, body, now=timestamp - 301)
    assert not signature_matches(
        "test-signing-key", f"t={timestamp},v0={valid}", body, now=timestamp
    )


@pytest.mark.asyncio
async def test_customer_creation_is_versioned_and_safe_to_repeat() -> None:
    """Customer creation retries send the same form and idempotency key."""
    received = []

    def post_customer(request: httpx.Request) -> httpx.Response:
        """Record the outgoing requests to Stripe's customers resource."""
        received.append(request)
        return httpx.Response(200, json={"id": "cus_prepaid"})

    async with stripe_http(
        "test-api-key", transport=httpx.MockTransport(post_customer)
    ) as http:
        stripe = StripeClient(http)
        assert await stripe.create_customer("org-123") == "cus_prepaid"
        assert await stripe.create_customer("org-123") == "cus_prepaid"

    assert len(received) == 2
    for request in received:
        assert (request.method, request.url.path) == ("POST", "/v1/customers")
        assert request.headers["stripe-version"] == "2025-12-15.clover"
        assert request.headers["idempotency-key"] == "create-customer:org-123"
        assert parse_qs(request.content.decode()) == {
            "metadata[organization_id]": ["org-123"]
        }


@pytest.mark.asyncio
async def test_charge_refunds_advances_the_provider_cursor() -> None:
    """A second page's partial refund is included even if absent in the webhook."""
    cursors = []

    def refunds_page(request: httpx.Request) -> httpx.Response:
        """Stripe sends one distinct succeeded refund per page for this charge."""
        assert (request.method, request.url.path) == ("GET", "/v1/refunds")
        assert request.url.params["charge"] == "ch_prepaid"
        after = request.url.params.get("starting_after")
        cursors.append(after)
        refund = "re_second" if after else "re_first"
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": refund,
                        "status": "succeeded",
                        "amount": 100,
                        "currency": "usd",
                        "payment_intent": "pi_prepaid",
                    }
                ],
                "has_more": not after,
            },
        )

    async with stripe_http(
        "test-api-key", transport=httpx.MockTransport(refunds_page)
    ) as http:
        refunds = await StripeClient(http).refunds("ch_prepaid")

    assert [refund.id for refund in refunds] == ["re_first", "re_second"]
    assert cursors == [None, "re_first"]
