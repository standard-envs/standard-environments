"""`clean` leaves a `Plain` list unwalked, so nothing it would have changed (NaN,
infinity, a numpy scalar) may reach one: the correlation rows are built to hold none."""

import json

import numpy as np
import pytest
from analyze_statistics_support import FIXTURES

from ge_api.services.analyze_statistics import (
    Plain,
    _correlation_rows,
    clean,
    group_statistics,
)


def test_clean_hands_a_plain_list_back_and_still_cleans_every_other_list():
    """The same list object comes back, while NaN, infinity and numpy scalars in any
    other list are turned into JSON values."""
    plain = Plain([{"a": "x", "b": "y", "r": 0.5}])
    out = clean(
        {"rows": plain, "other": [np.float64("nan"), np.int64(3), float("inf")]}
    )
    assert out["rows"] is plain
    assert out["other"] == [None, 3, None]


@pytest.mark.parametrize("dtype", [np.float64, np.float32])
def test_correlation_rows_store_none_for_nan_and_infinity_and_hold_only_python_types(
    dtype,
):
    """A constant task's NaN, and an infinity, become none; every other cell is a
    Python float, whatever precision the matrix had."""
    nan, inf = np.nan, np.inf
    corr = np.array([[1, nan, 0.5], [nan, nan, inf], [0.5, -inf, 1]], dtype=dtype)
    rows = _correlation_rows(["a", "b", "c"], corr)
    assert isinstance(rows, Plain) and len(rows) == 9
    assert [(r["a"], r["b"]) for r in rows[:4]] == [
        ("a", "a"),
        ("a", "b"),
        ("a", "c"),
        ("b", "a"),
    ]
    assert [r["r"] for r in rows] == [1.0, None, 0.5, None, None, None, 0.5, None, 1.0]
    assert all(r["r"] is None or type(r["r"]) is float for r in rows)
    json.dumps(list(rows), allow_nan=False)


@pytest.mark.parametrize("name", ["edges", "flat", "missing", "10x147"])
def test_the_stored_correlations_are_a_plain_list_that_holds_only_json_values(name):
    """A constant task, equal rewards and a skipped task leave no NaN, infinity or
    numpy value in `task_corr`, which `clean` no longer walks."""
    rows = group_statistics(*FIXTURES[name]())["task_corr"]
    assert isinstance(rows, Plain)
    assert all(r["r"] is None or type(r["r"]) is float for r in rows)
    assert all(type(r["a"]) is str and type(r["b"]) is str for r in rows)
    json.dumps(list(rows), allow_nan=False)


def test_a_group_of_two_has_no_correlations_to_store():
    """Below three compared groups the task section is empty, a plain empty list."""
    fixture = FIXTURES["3groups"]()
    out = group_statistics(fixture.values, fixture.ids[:2], fixture.ids[:2], set())
    assert out["task_corr"] == []
