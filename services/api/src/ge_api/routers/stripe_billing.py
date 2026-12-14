"""Owner-only Checkout and the signed Stripe endpoint that fulfills it."""

from __future__ import annotations

import logging
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError

from ge_api.db.session import get_sessionmaker
from ge_api.db.tables.stripe_billing import CheckoutStatus
from ge_api.deps import ApiConfig, DbSession, SessionUser
from ge_api.services.organizations import (
    OrganizationNotFound,
    OrganizationRefused,
    require_billing_owner,
)
from ge_api.services.stripe_billing import (
    EXPIRED_EVENT,
    STRIPE_EVENTS,
    CheckoutMismatch,
    StripeEvent,
    apply_stripe_event,
    confirm_checkout,
    expire_checkout,
    start_checkout,
)
from ge_api.services.stripe_client import (
    StripeClient,
    StripeUnavailable,
    signature_matches,
    stripe_http,
)
from ge_api.settings import ApiSettings

router = APIRouter()
logger = logging.getLogger(__name__)


class CheckoutRequest(BaseModel):
    """A prepaid amount in whole USD cents."""

    amount_usd_cents: int = Field(ge=500, strict=True)


class CheckoutCreated(BaseModel):
    """The hosted Stripe session for the requested top-up."""

    checkout_session_id: str
    checkout_url: str


class CheckoutConfirmed(BaseModel):
    """The local checkout state after checking for a settled Stripe payment."""

    checkout_session_id: str
    status: CheckoutStatus


def _stripe_key(api: ApiSettings) -> str:
    """Use the deployment's Stripe key only when the route needs the REST API."""
    key = api.stripe_secret_key
    if not key:
        raise HTTPException(503, "Stripe billing is not configured on this deployment")
    return key.get_secret_value()


def _web_origin(api: ApiSettings) -> str:
    """Use the configured public web origin for both Checkout return links."""
    try:
        origin = urlsplit(api.web_origin)
        if (
            origin.scheme in ("https", "http")
            and origin.hostname
            and origin.username is None
            and origin.path in ("", "/")
            and not origin.query
            and not origin.fragment
        ):
            return f"{origin.scheme}://{origin.netloc}"
    except ValueError:
        pass
    raise HTTPException(503, "Checkout return origin is not configured")


async def _require_owner(
    session: DbSession, principal: SessionUser, organization_id: UUID
) -> None:
    """Apply the existing personal/shared billing-owner rule."""
    try:
        async with session.begin():
            await require_billing_owner(session, principal.user_id, organization_id)
    except OrganizationNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except OrganizationRefused as exc:
        raise HTTPException(403, str(exc)) from exc


@router.post(
    "/organizations/{organization_id}/billing/checkout",
    tags=["organizations"],
    status_code=201,
    responses={
        403: {"description": "The caller is not a billing owner or used an API key"},
        404: {"description": "The organization is not visible to the caller"},
        503: {"description": "Stripe Checkout is unavailable or unconfigured"},
    },
)
async def create_stripe_checkout(
    organization_id: UUID,
    body: CheckoutRequest,
    session: DbSession,
    principal: SessionUser,
    api: ApiConfig,
) -> CheckoutCreated:
    """Start a Stripe top-up for a personal or shared organization its caller owns."""
    await _require_owner(session, principal, organization_id)
    # Review finding (rate cap) declined under Code rules 12 and 14. No measured
    # incident calls for a new cap. Each database transaction ends before Stripe I/O.
    key, origin = _stripe_key(api), _web_origin(api)
    try:
        async with stripe_http(key) as http:
            checkout_id, url = await start_checkout(
                session,
                StripeClient(http),
                organization_id,
                principal.user_id,
                body.amount_usd_cents,
                origin,
            )
    except (SQLAlchemyError, StripeUnavailable):
        raise HTTPException(503, "Stripe Checkout is unavailable") from None
    return CheckoutCreated(checkout_session_id=checkout_id, checkout_url=url)


@router.post(
    "/organizations/{organization_id}/billing/checkout/{session_id}/confirm",
    tags=["organizations"],
    responses={
        403: {"description": "The caller is not a billing owner or used an API key"},
        404: {
            "description": "The organization or checkout is not visible to the caller"
        },
        409: {
            "description": "Stripe's payment details do not match the stored checkout"
        },
        503: {"description": "Stripe Checkout is unavailable or unconfigured"},
    },
)
async def confirm_stripe_checkout(
    organization_id: UUID,
    session_id: str,
    session: DbSession,
    principal: SessionUser,
    api: ApiConfig,
) -> CheckoutConfirmed:
    """Apply a matching paid Checkout once, including on return from Stripe."""
    await _require_owner(session, principal, organization_id)
    try:
        async with stripe_http(_stripe_key(api)) as http:
            outcome = await confirm_checkout(
                session, StripeClient(http), session_id, organization_id=organization_id
            )
    except CheckoutMismatch as exc:
        raise HTTPException(409, str(exc)) from exc
    except (SQLAlchemyError, StripeUnavailable):
        raise HTTPException(503, "Stripe Checkout is unavailable") from None
    if outcome is None:
        raise HTTPException(404, "no such checkout")
    return CheckoutConfirmed(checkout_session_id=session_id, status=outcome)


@router.post("/stripe/webhook", include_in_schema=False)
async def stripe_webhook(request: Request, api: ApiConfig) -> Response:
    """Authenticate Stripe's raw delivery and acknowledge only after its commit."""
    secret = api.stripe_webhook_secret
    if not secret:
        raise HTTPException(404, "not found")
    body = await request.body()
    if not signature_matches(
        secret.get_secret_value(), request.headers.get("stripe-signature", ""), body
    ):
        raise HTTPException(401, "invalid signature")
    try:
        event = StripeEvent.model_validate_json(body)
    except ValidationError:
        raise HTTPException(400, "invalid Stripe event") from None
    if event.type not in STRIPE_EVENTS:
        return Response(status_code=200)
    try:
        key = None if event.type == EXPIRED_EVENT else _stripe_key(api)
        sessions = (
            getattr(request.app.state, "sessionmaker", None) or get_sessionmaker()
        )
        async with sessions() as session:
            if key is None:
                async with session.begin():
                    await expire_checkout(session, event)
            else:
                async with stripe_http(key) as http:
                    await apply_stripe_event(session, StripeClient(http), event)
    except ValidationError:
        raise HTTPException(400, "invalid Stripe event") from None
    except CheckoutMismatch as exc:
        raise HTTPException(409, str(exc)) from exc
    except (SQLAlchemyError, StripeUnavailable) as exc:
        logger.warning(
            "Stripe event %s could not be applied (%s)", event.id, type(exc).__name__
        )
        raise HTTPException(503, "Stripe event could not be applied") from None
    return Response(status_code=200)
