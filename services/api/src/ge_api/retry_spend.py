"""Canonical bounded Decimal representation for retry authority."""

from __future__ import annotations

from decimal import Decimal
from typing import cast

RETRY_SPEND_MAX_DIGITS = 20
RETRY_SPEND_DECIMAL_PLACES = 8
RETRY_SPEND_WHOLE_DIGITS = RETRY_SPEND_MAX_DIGITS - RETRY_SPEND_DECIMAL_PLACES


def canonical_retry_spend(value: Decimal) -> str:
    """Render supported retry spend without the ambient Decimal context."""
    rendered, digits, whole_digits, fractional_digits = _canonical_decimal(value)
    if (
        digits > RETRY_SPEND_MAX_DIGITS
        or whole_digits > RETRY_SPEND_WHOLE_DIGITS
        or fractional_digits > RETRY_SPEND_DECIMAL_PLACES
    ):
        raise ValueError("retry spend exceeds supported precision")
    return rendered


def canonical_derived_retry_spend(value: Decimal) -> str:
    """Render an exact stored or derived ceiling without request-only bounds."""
    rendered, _, _, _ = _canonical_decimal(value)
    return rendered


def _canonical_decimal(value: Decimal) -> tuple[str, int, int, int]:
    if not value.is_finite() or value < 0:
        raise ValueError("retry spend must be finite and non-negative")
    if value == 0:
        return "0", 0, 0, 0
    sign, raw_digits, raw_exponent = value.as_tuple()
    exponent = cast(int, raw_exponent)
    if sign:
        raise ValueError("retry spend must be non-negative")
    digits = list(raw_digits)
    while digits and digits[-1] == 0:
        digits.pop()
        exponent += 1
    coefficient = "".join(str(digit) for digit in digits)
    whole_digits = max(len(coefficient) + exponent, 0)
    fractional_digits = max(-exponent, 0)
    split = len(coefficient) + exponent
    if exponent >= 0:
        rendered = coefficient + ("0" * exponent)
    elif split > 0:
        rendered = f"{coefficient[:split]}.{coefficient[split:]}"
    else:
        rendered = f"0.{('0' * -split)}{coefficient}"
    return rendered, len(coefficient), whole_digits, fractional_digits
