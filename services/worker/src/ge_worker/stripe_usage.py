"""Deliver prepaid compute ledger charges to Stripe from the durable outbox."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime

import httpx
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables.stripe_billing import (
    STRIPE_USAGE_PENDING,
    StripeUsageDelivery,
    StripeUsageStatus,
)
from ge_api.services.stripe_billing import ensure_stripe_customer
from ge_api.services.stripe_client import StripeClient, StripeUnavailable
from ge_api.services.worker_wakes import (
    DELIVERY_BACKOFF_SECONDS,
    QUEUE_CHANNEL,
    STRIPE_USAGE_SUBJECT,
)

logger = logging.getLogger(__name__)
# Leave an hour for Stripe's 35-day timestamp window.
_EVENT_LIFETIME = timedelta(days=34, hours=23)


async def drain_stripe_usage(
    sessionmaker: async_sessionmaker[AsyncSession],
    stripe: StripeClient,
    event_name: str,
    stop: asyncio.Event,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> datetime | None:
    """Send due retries before fresh rows and return the next retry deadline."""
    while not stop.is_set():
        now = clock()
        # The pending index puts NULLs first. Keep it until measurements show
        # the sort is a bottleneck for the outbox (CLAUDE.md, Evidence 4–5).
        due_stmt = (
            sa.select(StripeUsageDelivery)
            .where(
                STRIPE_USAGE_PENDING,
                sa.or_(
                    StripeUsageDelivery.next_attempt_at.is_(None),
                    StripeUsageDelivery.next_attempt_at <= now,
                ),
            )
            .order_by(
                StripeUsageDelivery.next_attempt_at.asc().nulls_last(),
                StripeUsageDelivery.created_at,
            )
            .limit(1)
        )
        async with sessionmaker() as session:
            delivery = await session.scalar(due_stmt)
            if delivery is None:
                return await session.scalar(
                    sa.select(sa.func.min(StripeUsageDelivery.next_attempt_at)).where(
                        STRIPE_USAGE_PENDING,
                        StripeUsageDelivery.next_attempt_at > now,
                    )
                )
        await _deliver(sessionmaker, stripe, event_name, delivery, clock)
    return None


async def _deliver(
    sessionmaker: async_sessionmaker[AsyncSession],
    stripe: StripeClient,
    event_name: str,
    delivery: StripeUsageDelivery,
    clock: Callable[[], datetime],
) -> None:
    """Send one row outside a transaction, then persist the classified outcome."""
    expires_at = delivery.event_occurred_at + _EVENT_LIFETIME
    error = None
    retry_after = None
    try:
        if clock() > expires_at:
            error = "Stripe meter timestamp expired"
        else:
            async with sessionmaker() as session:
                customer = await ensure_stripe_customer(
                    session, stripe, delivery.organization_id
                )
            if clock() > expires_at:
                error = "Stripe meter timestamp expired"
            else:
                await stripe.create_meter_event(
                    event_name,
                    delivery.identifier,
                    int(delivery.event_occurred_at.timestamp()),
                    customer,
                    delivery.amount_usd_cents,
                )
    except (StripeUnavailable, httpx.TransportError, httpx.HTTPStatusError) as exc:
        error, retry_after = _stripe_failure(exc, clock())

    now = clock()
    attempts = delivery.attempts
    next_attempt_at = None
    status: StripeUsageStatus = "sent"
    if error is not None:
        status = "failed_permanent"
        remaining = (expires_at - now).total_seconds()
        if retry_after is not None and remaining > 0:
            status = "pending"
            exponent = min(attempts, int(remaining).bit_length())
            delay = max(retry_after, DELIVERY_BACKOFF_SECONDS * 2**exponent)
            next_attempt_at = now + timedelta(seconds=min(delay, remaining))
            attempts += 1

    async with sessionmaker() as session, session.begin():
        await session.execute(
            sa.update(StripeUsageDelivery)
            .where(
                StripeUsageDelivery.entry_id == delivery.entry_id, STRIPE_USAGE_PENDING
            )
            .values(
                status=status,
                attempts=attempts,
                next_attempt_at=next_attempt_at,
                sent_at=now if status == "sent" else None,
                last_error=error,
                updated_at=now,
            )
        )
    if status == "failed_permanent":
        logger.error(
            "Stripe usage delivery failed permanently entry_id=%s reason=%s",
            delivery.entry_id,
            error,
        )


def _stripe_failure(
    error: StripeUnavailable | httpx.TransportError | httpx.HTTPStatusError,
    now: datetime,
) -> tuple[str, float | None]:
    """Return safe error text and a retry delay, or None for a terminal response."""
    customer = isinstance(error, StripeUnavailable)
    cause = error.__cause__ if customer else error
    operation = "customer" if customer else "meter event"
    if not isinstance(cause, httpx.HTTPStatusError):
        return f"Stripe {operation} {type(cause or error).__name__}", 0.0
    response = cause.response
    status = response.status_code
    reason = f"Stripe {operation} HTTP {status}"
    if (
        status == 429
        or 500 <= status < 600
        or (customer and _customer_in_use(response))
    ):
        return reason, _retry_after(response.headers.get("Retry-After"), now)
    return reason, None


def _customer_in_use(response: httpx.Response) -> bool:
    """Recognize Stripe's conflict with the simultaneous Checkout customer create."""
    if response.status_code != 409:
        return False
    try:
        match response.json():
            case {"error": {"code": "idempotency_key_in_use"}}:
                return True
    except ValueError:
        pass
    return False


def _retry_after(value: str | None, now: datetime) -> float:
    """Read either HTTP Retry-After format, ignoring malformed values."""
    if value is None:
        return 0.0
    if value.isascii() and value.isdecimal():
        return float(value)
    try:
        retry_at = parsedate_to_datetime(value)
        return max(0.0, (retry_at - now).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return 0.0


async def wake_due_stripe_usage(sessionmaker: async_sessionmaker[AsyncSession]) -> int:
    """Re-send a lost wake when the deployment's reconcile finds due rows."""
    async with sessionmaker() as session, session.begin():
        due = await session.scalar(
            sa.select(
                sa.exists().where(
                    STRIPE_USAGE_PENDING,
                    sa.or_(
                        StripeUsageDelivery.next_attempt_at.is_(None),
                        StripeUsageDelivery.next_attempt_at <= sa.func.now(),
                    ),
                )
            )
        )
        if not due:
            return 0
        await session.execute(
            sa.select(sa.func.pg_notify(QUEUE_CHANNEL, STRIPE_USAGE_SUBJECT))
        )
    return 1
