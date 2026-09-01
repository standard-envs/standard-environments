"""Canonical bounded Decimal representation for retry authority."""

from __future__ import annotations

from decimal import Decimal
from typing import cast

RETRY_SPEND_MAX_DIGITS = 20
RETRY_SPEND_DECIMAL_PLACES = 8
RETRY_SPEND_WHOLE_DIGITS = RETRY_SPEND_MAX_DIGITS - RETRY_SPEND_DECIMAL_PLACES


def canonical_retry_spend(value: Decimal) -> str:
    """Render supported retry spend without the ambient Decimal context."""
    if not value.is_finite() or value < 0:
        raise ValueError("retry spend must be finite and non-negative")
    if value == 0:
        return "0"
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
    if (
        len(coefficient) > RETRY_SPEND_MAX_DIGITS
        or whole_digits > RETRY_SPEND_WHOLE_DIGITS
        or fractional_digits > RETRY_SPEND_DECIMAL_PLACES
    ):
        raise ValueError("retry spend exceeds supported precision")
    split = len(coefficient) + exponent
    if exponent >= 0:
        return coefficient + ("0" * exponent)
    if split > 0:
        return f"{coefficient[:split]}.{coefficient[split:]}"
    return f"0.{('0' * -split)}{coefficient}"
