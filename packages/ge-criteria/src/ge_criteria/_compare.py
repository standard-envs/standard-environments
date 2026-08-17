"""Shared value comparison used by every ge-criteria family.

The legacy ``spreadsheet_verifier`` carried ten value check types
(``exact_match``, ``contains``, ``regex``, ``between``, ...) bolted to a
spreadsheet-shaped config object.  The comparison logic is not actually
spreadsheet-specific -- the same ten operators are what a document cell, a SQL
result, or a JSON leaf needs.  So it lives here once and every family calls it.

Numeric coercion deliberately mirrors the legacy behaviour: currency symbols,
thousands separators, and trailing percent signs are stripped before the cast,
because real-world artifacts store "$1,234.50" and "12%" and a grader that
rejects those is wrong about the task, not about the number.
"""

from __future__ import annotations

import re
from typing import Any

# Operators that compare the value as text.
TEXT_OPS = frozenset({"exact_match", "contains", "not_contains", "regex"})
# Operators that coerce to a number first.
NUMERIC_OPS = frozenset({"equals_number", "greater_than", "less_than", "between"})
# Operators that only look at presence.
PRESENCE_OPS = frozenset({"is_empty", "not_empty"})

OPS = TEXT_OPS | NUMERIC_OPS | PRESENCE_OPS

# Relative tolerance for equals_number, matching the legacy verifier. Floats
# that survived a spreadsheet round-trip are rarely bit-identical.
_NUMERIC_RTOL = 1e-4
_CURRENCY_RE = re.compile(r"[$€£¥,\s]")


class CheckError(ValueError):
    """Raised when a check is misconfigured (bad operator, missing bound).

    Distinct from a check that simply fails: a misconfigured check is an
    authoring bug and should surface loudly rather than scoring 0.0 silently.
    """


def is_empty(value: Any) -> bool:
    """True when *value* should count as an empty cell.

    Treats ``None``, whitespace-only strings, and NaN as empty -- the three
    ways an absent value arrives from openpyxl, csv, and a numeric column.
    """
    if value is None:
        return True
    if isinstance(value, str) and not value.strip():
        return True
    # NaN is the third way an absent value arrives, alongside None and "".
    return isinstance(value, float) and value != value


def to_number(value: Any) -> float | None:
    """Coerce *value* to a float, or return None if it is not numeric.

    Strips currency symbols and separators, and divides trailing-percent values
    by 100 so "12%" compares equal to 0.12.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if value is None:
        return None

    cleaned = _CURRENCY_RE.sub("", str(value))
    if not cleaned:
        return None
    try:
        if cleaned.endswith("%"):
            return float(cleaned[:-1]) / 100
        return float(cleaned)
    except ValueError:
        return None


def compare(
    actual: Any,
    op: str,
    *,
    expected: Any = None,
    minimum: float | None = None,
    maximum: float | None = None,
    case_sensitive: bool = False,
) -> bool:
    """Apply operator *op* to *actual* and return whether it passes.

    Args:
        actual: The observed value, of any type.
        op: One of the members of :data:`OPS`.
        expected: Comparison operand for the text operators and
            ``equals_number``.
        minimum: Lower bound for ``greater_than`` and ``between``.
        maximum: Upper bound for ``less_than`` and ``between``.
        case_sensitive: Whether text operators respect case. Defaults to
            False, matching the legacy verifier.

    Raises:
        CheckError: If *op* is unknown or a required operand is missing.
    """
    if op not in OPS:
        raise CheckError(f"unknown operator {op!r}; expected one of {sorted(OPS)}")

    empty = is_empty(actual)

    if op == "is_empty":
        return empty
    if op == "not_empty":
        return not empty

    if op in NUMERIC_OPS:
        return _compare_numeric(actual, op, expected, minimum, maximum)

    return _compare_text(actual, op, expected, empty, case_sensitive)


def _compare_text(
    actual: Any, op: str, expected: Any, empty: bool, case_sensitive: bool
) -> bool:
    actual_str = "" if empty else str(actual)

    if op == "exact_match":
        # An unset `expected` means "expected to be blank", which is the legacy
        # behaviour and the only reading that keeps exact_match total.
        want = "" if expected is None else str(expected)
        if case_sensitive:
            return actual_str == want
        return actual_str.casefold() == want.casefold()

    if expected is None:
        raise CheckError(f"operator {op!r} requires `expected`")
    want = str(expected)

    if op == "regex":
        try:
            flags = 0 if case_sensitive else re.IGNORECASE
            return bool(re.search(want, actual_str, flags))
        except re.error as exc:
            raise CheckError(f"invalid regex {want!r}: {exc}") from exc

    if not case_sensitive:
        hit = want.casefold() in actual_str.casefold()
    else:
        hit = want in actual_str

    return hit if op == "contains" else not hit


def _compare_numeric(
    actual: Any, op: str, expected: Any, minimum: float | None, maximum: float | None
) -> bool:
    # Validate the rubric before looking at the artifact. A missing bound is an
    # authoring bug and must raise whatever the cell happens to contain --
    # otherwise a typo'd rubric reports "failed" on non-numeric data and
    # "misconfigured" on numeric data, which is the worst of both.
    want: float | None = None
    if op == "equals_number":
        want = to_number(expected)
        if want is None:
            raise CheckError(
                "operator 'equals_number' requires a numeric `expected`, "
                f"got {expected!r}"
            )
    elif op == "greater_than" and minimum is None:
        raise CheckError("operator 'greater_than' requires `minimum`")
    elif op == "less_than" and maximum is None:
        raise CheckError("operator 'less_than' requires `maximum`")
    elif op == "between" and (minimum is None or maximum is None):
        raise CheckError("operator 'between' requires both `minimum` and `maximum`")

    number = to_number(actual)
    if number is None:
        # Not a configuration error -- the artifact simply does not hold a
        # number where one was required, which is a legitimate failure.
        return False

    if op == "equals_number":
        assert want is not None
        tolerance = abs(want) * _NUMERIC_RTOL if want else _NUMERIC_RTOL
        return abs(number - want) <= tolerance
    if op == "greater_than":
        return number > minimum  # type: ignore[operator]
    if op == "less_than":
        return number < maximum  # type: ignore[operator]
    return minimum <= number <= maximum  # type: ignore[operator]
