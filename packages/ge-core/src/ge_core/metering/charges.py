"""What an account is charged for an attempt: the only amount it is ever sent."""

from __future__ import annotations

from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

from ge_core.metering.payer import Payer
from ge_core.metering.pricing import (
    _CENT_SNAP,
    MICROS_PER_CENT,
    SERVICE_MINIMUM_SECONDS,
    estimate_from_rate,
    service_for,
)
from ge_core.metering.usage import BILL_DAY

#: The first bill day whose launches are charged; earlier ones carry an older markup.
CHARGES_FROM = date(2026, 12, 8)


def launch_is_charged(started_at: datetime) -> bool:
    """Whether charges had begun on the bill day of a launch at *started_at*."""
    return started_at.astimezone(BILL_DAY).date() >= CHARGES_FROM


def charge_cents(
    *,
    lane: str,
    charge_micros_per_second: Decimal | None,
    payer: Payer | None,
    started_at: datetime,
    running_at: datetime | None,
    ended_at: datetime | None,
) -> int | None:
    """Whole cents for one attempt at the rate fixed when it launched; None when it is
    still running, the account does not pay for it, or it launched with no price."""
    if (
        payer is not Payer.USER
        or charge_micros_per_second is None
        or ended_at is None
        or not launch_is_charged(started_at)
    ):
        return None
    ran = (ended_at - running_at).total_seconds() if running_at is not None else 0.0
    return estimate_from_rate(lane, charge_micros_per_second, Decimal(str(ran)))


def running_charge_cents(
    *,
    lane: str,
    charge_micros_per_second: Decimal | None,
    started_at: datetime,
    running_at: datetime | None,
    now: datetime,
) -> int:
    """In-flight whole cents accrued so far for an open, running attempt; 0 while
    queued, unpriced, or launched before charges began."""
    if (
        charge_micros_per_second is None
        or running_at is None
        or not launch_is_charged(started_at)
    ):
        return 0
    elapsed = Decimal(str(max((now - running_at).total_seconds(), 0.0)))
    minimum = SERVICE_MINIMUM_SECONDS.get(service_for(lane), Decimal(0))
    return estimate_from_rate(lane, charge_micros_per_second, max(elapsed, minimum))


def transfer_charge_cents(total_charge_micros: Decimal) -> int:
    """Whole cents (half up) from summed exact transfer charge micro-dollars."""
    if total_charge_micros <= 0:
        return 0
    cents = (total_charge_micros / MICROS_PER_CENT).quantize(_CENT_SNAP)
    return int(cents.quantize(Decimal(1), rounding=ROUND_HALF_UP))
