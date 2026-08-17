"""Unit tests for the shared operator core.

Every family routes through `compare`, so a bug here is a bug in all of them.
Tested directly rather than through a criterion because these cases are about
coercion rules, not about reading files.
"""

from __future__ import annotations

import pytest

from ge_criteria._compare import CheckError, compare, is_empty, to_number


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, True),
        ("", True),
        ("   ", True),
        (float("nan"), True),
        (0, False),
        ("0", False),
        (False, False),
        ("x", False),
    ],
)
def test_is_empty(value, expected):
    assert is_empty(value) is expected


@pytest.mark.parametrize(
    "value,expected",
    [
        ("1234.5", 1234.5),
        ("$1,234.50", 1234.5),
        ("€980", 980.0),
        ("12%", 0.12),
        ("2,100.00", 2100.0),
        (42, 42.0),
        ("abc", None),
        ("", None),
        (None, None),
        (True, None),  # bool is not a number here: it is a flag
    ],
)
def test_to_number(value, expected):
    assert to_number(value) == expected


@pytest.mark.parametrize(
    "actual,op,kwargs,expected",
    [
        ("North", "exact_match", {"expected": "north"}, True),
        ("North", "exact_match", {"expected": "north", "case_sensitive": True}, False),
        ("on track", "contains", {"expected": "TRACK"}, True),
        ("on track", "not_contains", {"expected": "late"}, True),
        ("A-1001", "regex", {"expected": r"^A-\d{4}$"}, True),
        ("B-1001", "regex", {"expected": r"^A-\d{4}$"}, False),
        (1200.5, "equals_number", {"expected": 1200.5}, True),
        ("$1,200.50", "equals_number", {"expected": 1200.5}, True),
        (1200.50001, "equals_number", {"expected": 1200.5}, True),  # within rtol
        (1300, "equals_number", {"expected": 1200.5}, False),
        (1500, "greater_than", {"minimum": 1000}, True),
        (1500, "less_than", {"maximum": 1000}, False),
        (1500, "between", {"minimum": 1000, "maximum": 2000}, True),
        (2500, "between", {"minimum": 1000, "maximum": 2000}, False),
        ("", "is_empty", {}, True),
        ("x", "not_empty", {}, True),
    ],
)
def test_operators(actual, op, kwargs, expected):
    assert compare(actual, op, **kwargs) is expected


def test_non_numeric_fails_numeric_op_without_raising():
    """A cell holding text where a number was wanted is a task failure."""
    assert compare("not a number", "greater_than", minimum=0) is False


def test_exact_match_with_no_expected_means_blank():
    assert compare("", "exact_match") is True
    assert compare("x", "exact_match") is False


@pytest.mark.parametrize(
    "op,kwargs,message",
    [
        ("nonsense", {}, "unknown operator"),
        ("contains", {}, "requires `expected`"),
        ("greater_than", {}, "requires `minimum`"),
        ("less_than", {}, "requires `maximum`"),
        ("between", {"minimum": 1}, "requires both"),
        ("equals_number", {"expected": "abc"}, "numeric `expected`"),
        ("regex", {"expected": "([unclosed"}, "invalid regex"),
    ],
)
def test_misconfiguration_raises_rather_than_scoring_zero(op, kwargs, message):
    with pytest.raises(CheckError, match=message):
        compare("value", op, **kwargs)
