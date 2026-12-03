"""Pure tests for ordering the leaderboard by viewer-chosen columns before paging."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, cast

import pytest
from leaderboard_sort_support import _rows

from ge_api.schemas import BenchmarkLeaderboardRow
from ge_api.services import leaderboard_sort
from ge_api.services.leaderboard_sort import (
    model_label,
    order_page,
    parse_sort,
    sort_rows,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

#: Every test here stubs `populate_usage`, so the session is never used.
NO_SESSION = cast("AsyncSession", None)


def _names(rows: list[BenchmarkLeaderboardRow]) -> list[str]:
    """The model names in order, so a failing assertion reads as a list of names."""
    return [row.configuration.model_name for row in rows]


def _ids(rows: list[BenchmarkLeaderboardRow]) -> list[int]:
    """The object identities in order, to show which row objects a stub received."""
    return [id(row) for row in rows]


def _record_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> list[list[BenchmarkLeaderboardRow]]:
    """Swap the DB usage reader for a stub that records the rows of each call."""
    calls: list[list[BenchmarkLeaderboardRow]] = []

    async def record(session, rows, roots) -> None:
        """Keep the rows the real reader would have summed."""
        calls.append(list(rows))

    monkeypatch.setattr(leaderboard_sort, "populate_usage", record)
    return calls


def test_absent_values_sort_last_in_both_directions() -> None:
    """A row with no value goes last whether the column sorts up or down."""
    rows = _rows(
        low={"mean_score": 0.2},
        absent={"mean_score": None},
        high={"mean_score": 0.9},
    )
    assert _names(sort_rows(rows, [("mean_score", False)])) == [
        "low",
        "high",
        "absent",
    ]
    assert _names(sort_rows(rows, [("mean_score", True)])) == [
        "high",
        "low",
        "absent",
    ]


def test_later_keys_break_ties_in_order() -> None:
    """The first key decides the order; a later key only orders rows it ties."""
    rows = _rows(
        a={"mean_score": 0.5, "completed_rounds": 3},
        b={"mean_score": 0.5, "completed_rounds": 1},
        c={"mean_score": 0.9, "completed_rounds": 2},
    )
    ordered = sort_rows(rows, [("mean_score", True), ("rounds", False)])
    assert _names(ordered) == ["c", "b", "a"]


def test_tied_rows_keep_rank_order_both_ways() -> None:
    """Rows with equal values keep the board's rank order, up or down."""
    rows = _rows(a={"mean_score": 0.5}, b={"mean_score": 0.5}, c={"mean_score": 0.5})
    assert _names(sort_rows(rows, [("mean_score", True)])) == ["a", "b", "c"]
    assert _names(sort_rows(rows, [("mean_score", False)])) == ["a", "b", "c"]


def test_text_columns_compare_case_blind() -> None:
    """Model names sort by their letters whatever their case."""
    rows = _rows(Zeta={}, alpha={})
    assert _names(sort_rows(rows, [("model", False)])) == ["alpha", "Zeta"]


def test_digit_runs_compare_as_numbers() -> None:
    """Run 9 sorts before run 10, as a reader expects."""
    rows = _rows(**{"run 10": {}, "run 9": {}})
    assert _names(sort_rows(rows, [("model", False)])) == ["run 9", "run 10"]


def test_long_digit_runs_compare_by_length_without_int() -> None:
    """A run of 5,000 digits sorts by length, not through int(), which refuses it."""
    longer = "r" + "1" * 5000
    shorter = "r" + "9" * 4999
    rows = _rows(**{longer: {}, shorter: {}})
    assert _names(sort_rows(rows, [("model", False)])) == [shorter, longer]


def test_zero_padded_digit_runs_compare_by_their_number() -> None:
    """Leading zeros do not count, so run 007 sorts before run 10."""
    rows = _rows(**{"run 10": {}, "run 007": {}})
    assert _names(sort_rows(rows, [("model", False)])) == ["run 007", "run 10"]


def test_parse_sort_keeps_priority_and_direction() -> None:
    """Items keep their order, and desc maps to True while asc maps to False."""
    assert parse_sort(["mean_score:desc", "rounds:asc", "pass@3:desc"]) == [
        ("mean_score", True),
        ("rounds", False),
        ("pass@3", True),
    ]


@pytest.mark.parametrize(
    ("items", "message"),
    [
        (["nope:asc"], "unknown leaderboard sort column: nope"),
        (["rank:up"], "leaderboard sort direction must be asc or desc: rank:up"),
        (["rank:asc", "rank:desc"], "leaderboard sort repeats column: rank"),
        (["pass@0:asc"], "unknown leaderboard sort column: pass@0"),
        (["rank"], "leaderboard sort direction must be asc or desc: rank"),
    ],
)
def test_parse_sort_refuses_each_malformed_item(items, message) -> None:
    """Each malformed item raises a ValueError that names what was wrong."""
    with pytest.raises(ValueError, match=re.escape(message)):
        parse_sort(items)


# Removing sort_rows' skip for a k no row estimates changes no output: every row
# stays absent either way. No test enters that skip, so removing it is an
# equivalent mutant, one that no test can kill. A raise on a missing k fails
# the test below, which has a row without it.
def test_pass_at_k_missing_estimate_sorts_last_ascending() -> None:
    """A row with no pass@3 estimate goes last, not in as a zero."""
    rows = _rows(
        estimated={"pass_at_k": {"3": 0.5}},
        unestimated={"pass_at_k": {}},
    )
    assert _names(sort_rows(rows, [("pass@3", False)])) == [
        "estimated",
        "unestimated",
    ]


def test_zero_task_row_sorts_last_not_as_zero() -> None:
    """A row with no tasks has no ratio, so under tasks asc it goes last, not first."""
    rows = _rows(
        none={"task_count": 0, "covered_tasks": 0},
        half={"task_count": 4, "covered_tasks": 2},
        most={"task_count": 4, "covered_tasks": 3},
    )
    assert _names(sort_rows(rows, [("tasks", False)])) == ["half", "most", "none"]


@pytest.mark.parametrize(
    ("column", "field"),
    [
        ("tokens", "total_tokens"),
        ("completion", "completion_seconds"),
        ("cost", "cost_usd"),
    ],
)
def test_unsummed_usage_row_sorts_last_under_each_usage_column(column, field) -> None:
    """A row whose usage was never summed has no value, so it goes last, not as zero."""
    rows = _rows(low={field: 1}, high={field: 9}, unsummed={})
    rows[2].usage.per_round = None
    assert _names(sort_rows(rows, [(column, False)])) == ["low", "high", "unsummed"]


@pytest.mark.parametrize(
    ("column", "field"),
    [
        ("tokens", "total_tokens"),
        ("completion", "completion_seconds"),
        ("cost", "cost_usd"),
    ],
)
def test_usage_values_order_rows_by_value_both_ways(column, field) -> None:
    """Usage values order rows by their number, up or down, not by rank order."""
    rows = _rows(high={field: 9}, low={field: 1}, mid={field: 5})
    assert _names(sort_rows(rows, [(column, False)])) == ["low", "mid", "high"]
    assert _names(sort_rows(rows, [(column, True)])) == ["high", "mid", "low"]


@pytest.mark.parametrize(
    ("column", "field"),
    [
        ("tokens", "total_tokens"),
        ("completion", "completion_seconds"),
        ("cost", "cost_usd"),
    ],
)
async def test_usage_is_summed_before_the_sort_picks_the_page(
    monkeypatch, column, field
) -> None:
    """Usage is summed before the sort, so its values, not rank order, pick the page."""
    summed = {
        row.configuration.model_name: row.usage.per_round
        for row in _rows(a={field: 9}, b={field: 1}, c={field: 5}, d={field: 7})
    }

    async def fill(session, rows, roots) -> None:
        """Give each row the usage the real reader would have summed."""
        for row in rows:
            row.usage.per_round = summed.get(row.configuration.model_name)

    monkeypatch.setattr(leaderboard_sort, "populate_usage", fill)
    ranked = _rows(a={}, b={}, c={}, d={})
    for row in ranked:
        row.usage.per_round = None
    page = await order_page(
        NO_SESSION,
        ranked,
        {},
        [(column, False)],
        offset=1,
        limit=2,
        include_usage=False,
        incomplete=[],
    )
    assert _names(page) == ["c", "d"]


def test_model_label_formats_parameters() -> None:
    """Whole floats print as ints, lists join with spaces, and empty parts drop out."""
    row = _rows(m={})[0]
    row.configuration.model_quantization = None
    row.configuration.model_parameters = {
        "temperature": 1.0,
        "top_p": 0.5,
        "stop": ["a", "b"],
    }
    row.configuration.model_load_settings = {}
    assert model_label(row) == "m · temperature 1 · top_p 0.5 · stop a b"


@pytest.mark.parametrize("include_usage", [True, False])
@pytest.mark.parametrize("column", ["tokens", "completion", "cost"])
async def test_usage_sort_sums_the_whole_board_before_paging(
    monkeypatch, column, include_usage
) -> None:
    """A usage key sums every ranked and incomplete row first, even with usage off."""
    calls = _record_usage(monkeypatch)
    ranked = _rows(
        a={"mean_score": 0.9},
        b={"mean_score": 0.7},
        c={"mean_score": 0.5},
        d={"mean_score": 0.3},
    )
    incomplete = _rows(x={})
    page = await order_page(
        NO_SESSION,
        ranked,
        {},
        [("mean_score", True), (column, False)],
        offset=1,
        limit=2,
        include_usage=include_usage,
        incomplete=incomplete,
    )
    assert len(calls) == 1
    assert _ids(calls[0]) == _ids([*ranked, *incomplete])
    assert _names(page) == ["b", "c"]
    assert not set(_ids(incomplete)) & set(_ids(page))


async def test_non_usage_sort_sums_only_the_page_and_incomplete_rows(
    monkeypatch,
) -> None:
    """A sort with no usage column sums the returned page and the incomplete rows."""
    calls = _record_usage(monkeypatch)
    ranked = _rows(a={"mean_score": 0.9}, b={"mean_score": 0.7}, c={"mean_score": 0.5})
    incomplete = _rows(x={})
    page = await order_page(
        NO_SESSION,
        ranked,
        {},
        [("mean_score", True)],
        offset=0,
        limit=2,
        include_usage=True,
        incomplete=incomplete,
    )
    assert len(calls) == 1
    assert _ids(calls[0]) == _ids([*page, *incomplete])
    assert id(ranked[2]) not in _ids(calls[0])
    assert not set(_ids(incomplete)) & set(_ids(page))


async def test_usage_off_sums_nothing_for_a_non_usage_sort(monkeypatch) -> None:
    """With include_usage off, a sort with no usage column sums no rows at all."""
    calls = _record_usage(monkeypatch)
    ranked = _rows(a={"mean_score": 0.9}, b={"mean_score": 0.7}, c={"mean_score": 0.5})
    await order_page(
        NO_SESSION,
        ranked,
        {},
        [("mean_score", True)],
        offset=0,
        limit=2,
        include_usage=False,
        incomplete=_rows(x={}),
    )
    assert calls == []


async def test_order_page_returns_the_requested_slice(monkeypatch) -> None:
    """The page is the sorted board's slice, and it holds no incomplete row."""
    _record_usage(monkeypatch)
    ranked = _rows(
        c={"mean_score": 0.5},
        a={"mean_score": 0.9},
        e={"mean_score": 0.1},
        b={"mean_score": 0.7},
        d={"mean_score": 0.3},
    )
    incomplete = _rows(x={})
    page = await order_page(
        NO_SESSION,
        ranked,
        {},
        [("mean_score", True)],
        offset=1,
        limit=2,
        include_usage=False,
        incomplete=incomplete,
    )
    assert _names(page) == ["b", "c"]
    assert not set(_ids(incomplete)) & set(_ids(page))
