"""A chosen sort orders the whole board before paging, and survives stored reads."""

import json
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from leaderboard_groups_support import comparison_document as saved_group
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_comparison_reads import PRINCIPAL
from test_custom_benchmark_leaderboard import _launch, _read
from test_custom_benchmark_rounds_api import _benchmark, _trial
from test_leaderboard_groups import _save, _settings
from test_sync_reads import sync_enabled  # noqa: F401 -- replica identity fixture

from ge_api.comparison_contracts import ComparisonSelection
from ge_api.schemas import BenchmarkLeaderboardRow
from ge_api.services import comparison_reads, leaderboard_sort
from ge_api.services.comparison_reads import (
    comparison_document,
    prepare_comparison_once,
    register_comparisons,
    renew_comparisons,
)
from ge_api.services.leaderboard_sort import order_page, parse_sort, sort_rows
from ge_api.services.sync_reads import authorization_epoch
from ge_api.testing import drain_score_queue

#: The page the code-review benchmark's Group 2 served in production.
RECORDED = Path(__file__).parents[3] / (
    "web/src/data/__fixtures__/code-review-leaderboard-group-page.json"
)


def _rows(**changes: dict[str, object]) -> list[BenchmarkLeaderboardRow]:
    """Recorded rows renamed by model, with per-row field or per-round usage changes."""
    page = json.loads(RECORDED.read_text())
    base = BenchmarkLeaderboardRow.model_validate(page["items"][0])
    rows = []
    for rank, (name, fields) in enumerate(changes.items(), 1):
        row = base.model_copy(deep=True)
        row.configuration_id = f"sha256:{name * 64}"
        row.configuration.model_name = name
        row.rank = rank
        assert row.usage.per_round is not None
        for key, value in fields.items():
            if key in type(row.usage.per_round).model_fields:
                setattr(row.usage.per_round, key, value)
            else:
                setattr(row, key, value)
        rows.append(row)
    return rows


def _names(rows: list[BenchmarkLeaderboardRow]) -> list[str]:
    """Each row's model name, in order."""
    return [row.configuration.model_name for row in rows]


def test_parse_reads_priority_and_refuses_unknown_or_repeated_columns():
    """Keys keep their order; any k parses; a bad column or repeat never reaches SQL."""
    assert parse_sort(["mean_score:desc", "pass@16:asc"]) == [
        ("mean_score", True),
        ("pass@16", False),
    ]
    for items in (
        ["price:asc"],
        ["cost:up"],
        ["cost:asc", "cost:desc"],
        ["pass@0:asc"],
    ):
        with pytest.raises(ValueError):
            parse_sort(items)


def test_each_key_breaks_the_ties_of_the_keys_before_it():
    """Equal mean scores fall to completion time ascending, then cost descending."""
    rows = _rows(
        a={"mean_score": 0.5, "completion_seconds": 300.0, "cost_usd": 1.0},
        b={"mean_score": 0.9, "completion_seconds": 900.0, "cost_usd": 1.0},
        c={"mean_score": 0.5, "completion_seconds": 100.0, "cost_usd": 1.0},
        d={"mean_score": 0.5, "completion_seconds": 100.0, "cost_usd": 4.0},
    )
    keys = parse_sort(["mean_score:desc", "completion:asc", "cost:desc"])
    assert _names(sort_rows(rows, keys)) == ["b", "d", "c", "a"]


def test_rows_equal_on_every_key_keep_rank_order():
    """No coin flips: a full tie keeps the board's own order in both directions."""
    rows = _rows(a={"mean_score": 0.5}, b={"mean_score": 0.5}, c={"mean_score": 0.5})
    assert _names(sort_rows(rows, parse_sort(["mean_score:desc"]))) == ["a", "b", "c"]
    assert _names(sort_rows(rows, parse_sort(["mean_score:asc"]))) == ["a", "b", "c"]


@pytest.mark.parametrize("direction", ["asc", "desc"])
def test_not_recorded_values_sort_last_either_way(direction):
    """A row whose usage was never recorded trails the rows that have a cost."""
    rows = _rows(a={"cost_usd": None}, b={"cost_usd": 2.0}, c={"cost_usd": 1.0})
    expected = ["c", "b", "a"] if direction == "asc" else ["b", "c", "a"]
    assert _names(sort_rows(rows, parse_sort([f"cost:{direction}"]))) == expected


def test_text_columns_compare_version_numbers_as_numbers():
    """Harness 0.164 follows 0.99, and reasoning compares case-blind text."""
    rows = _rows(a={}, b={})
    rows[0].configuration.harness_version = "0.164.0"
    rows[1].configuration.harness_version = "0.99.0"
    assert _names(sort_rows(rows, parse_sort(["harness:asc"]))) == ["b", "a"]
    rows[0].configuration.reasoning_effort = "Low"
    rows[1].configuration.reasoning_effort = "high"
    assert _names(sort_rows(rows, parse_sort(["reasoning:asc"]))) == ["b", "a"]


def test_digit_runs_past_the_int_limit_still_sort_by_value():
    """A stored label with a 5,000-digit run sorts numerically instead of raising."""
    rows = _rows(a={}, b={}, c={})
    rows[0].configuration.harness_version = "9" * 5000
    rows[1].configuration.harness_version = "1" + "0" * 4999
    rows[2].configuration.harness_version = "0099"
    order = sort_rows(rows, parse_sort(["harness:asc"]))
    assert _names(order) == ["c", "b", "a"]


def test_model_sorts_by_the_label_its_cell_shows():
    """One model run with different frozen values sorts by those values, as shown."""
    rows = _rows(a={}, b={}, c={})
    for row in rows:
        row.configuration.model_name = "qwen3"
    rows[0].configuration.model_parameters = {"temperature": 0.8}
    rows[1].configuration.model_parameters = {"temperature": 0.2}
    rows[2].configuration.model_parameters = {"temperature": 0.2}
    rows[2].configuration.model_load_settings = {"cache_type_kv": "q8_0"}
    order = sort_rows(rows, parse_sort(["model:asc"]))
    assert [row.configuration_id[7] for row in order] == ["b", "c", "a"]


def test_pass_at_k_sorts_by_any_estimated_k():
    """A k the rows estimate sorts; a row without that estimate trails."""
    rows = _rows(
        a={"pass_at_k": {"3": 0.2}}, b={"pass_at_k": {}}, c={"pass_at_k": {"3": 0.7}}
    )
    assert _names(sort_rows(rows, parse_sort(["pass@3:desc"]))) == ["c", "a", "b"]


def test_each_row_value_is_read_once_per_key(monkeypatch):
    """Partitioning and sorting share one read per row, so a costly key builds once."""
    rows = _rows(a={"cost_usd": 3.0}, b={"cost_usd": None}, c={"cost_usd": 1.0})
    reads = []
    value = leaderboard_sort._value
    monkeypatch.setattr(
        leaderboard_sort,
        "_value",
        lambda row, column: reads.append(row.configuration_id) or value(row, column),
    )
    assert _names(sort_rows(rows, parse_sort(["cost:asc"]))) == ["c", "a", "b"]
    assert sorted(reads) == sorted(row.configuration_id for row in rows)


def test_a_pass_at_k_no_row_estimates_costs_no_pass(monkeypatch):
    """Hundreds of unestimated `pass@N` keys read no row; only real keys are scanned."""
    rows = _rows(a={"pass_at_k": {"3": 0.2}}, b={"pass_at_k": {"3": 0.7}})
    reads = []
    value = leaderboard_sort._value
    monkeypatch.setattr(
        leaderboard_sort,
        "_value",
        lambda row, column: reads.append(column) or value(row, column),
    )
    sort = parse_sort([f"pass@{k}:asc" for k in range(4, 400)] + ["pass@3:desc"])
    assert _names(sort_rows(rows, sort)) == ["b", "a"]
    assert set(reads) == {"pass@3"}


@pytest.mark.parametrize(
    ("sort", "summed", "shown"),
    [(["cost:asc"], ["a", "b", "c"], ["a"]), (["mean_score:asc"], ["c"], ["c"])],
)
async def test_usage_is_summed_for_the_rows_the_page_shows(
    monkeypatch, sort, summed, shown
):
    """A usage sort sums every row first; any other sort sums only the shown page."""
    rows = _rows(a={"mean_score": 0.9}, b={"mean_score": 0.5}, c={"mean_score": 0.1})
    seen: list[str] = []

    async def record(_session, chosen, _roots):
        """Note which rows had usage summed."""
        seen.extend(row.configuration.model_name for row in chosen)

    monkeypatch.setattr(leaderboard_sort, "populate_usage", record)
    page = await order_page(
        AsyncMock(), rows, {}, parse_sort(sort), offset=0, limit=1, include_usage=True
    )
    assert seen == summed
    assert _names(page) == shown


@pytest.mark.parametrize("saved", [False, True])
async def test_sort_orders_the_whole_board_before_paging(client, session, users, saved):
    """The cheapest row heads page 1 though it ranks last, so the sort spans pages."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    for model, reward, cost in (("a", 1.0, 3.0), ("b", 0.5, 2.0), ("c", 0.0, 1.0)):
        await _trial(session, group, tasks[0], model=model, reward=reward, cost=cost)
    await session.flush()
    params: dict = {"limit": 2, "sort": "cost:asc"}
    if saved:
        settings = await _settings(client, benchmark)
        document = saved_group(settings, harness_versions={"codex": ["1.0.0"]})
        response = await _save(client, benchmark, settings, document)
        assert response.status_code == 200, response.text
        params["group_id"] = document["group_id"]
    first = (await _read(client, benchmark, **params)).json()
    assert _names_of(first) == ["c", "b"]
    assert [row["rank"] for row in first["items"]] == [3, 2]
    assert first["items"][0]["usage"]["per_round"]["cost_usd"] == 1.0
    assert first["total"] == 3
    second = (await _read(client, benchmark, offset=2, **params)).json()
    assert _names_of(second) == ["a"]
    bad = await _read(client, benchmark, sort="price:asc")
    assert bad.status_code == 422, bad.text


def _names_of(page: dict) -> list[str]:
    """Each served row's model name, in order."""
    return [row["configuration"]["model_name"] for row in page["items"]]


def test_unsorted_keys_stay_as_stored_and_sorted_keys_match_zero():
    """Python appends the sort exactly where the Zero client does, only when chosen."""
    benchmark = "00000000-0000-4000-8000-000000000001"
    plain = ComparisonSelection(benchmark_id=benchmark)
    assert plain.request_key() == f'["{benchmark}",null,null,null,0,null]'
    assert ComparisonSelection(benchmark_id=benchmark, sort=[]).request_key() == (
        plain.request_key()
    )
    sorted_key = ComparisonSelection(
        benchmark_id=benchmark, sort=["mean_score:desc", "pass@2:asc"]
    ).request_key()
    assert sorted_key == (
        f'["{benchmark}",null,null,null,0,null,["mean_score:desc","pass@2:asc"]]'
    )
    with pytest.raises(ValidationError, match="unknown leaderboard sort column"):
        ComparisonSelection(benchmark_id=benchmark, sort=["price:asc"])


@pytest.mark.usefixtures("sync_enabled")
async def test_a_sorted_read_keeps_its_order_through_storage(
    client, session, users, monkeypatch
):
    """Renewal and the preparer rebuild the sorted selection, and its document holds
    the REST page in the same cheapest-first order."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    for model, reward, cost in (("a", 1.0, 3.0), ("b", 0.5, 2.0), ("c", 0.0, 1.0)):
        await _trial(session, group, tasks[0], model=model, reward=reward, cost=cost)
    await drain_score_queue(session)
    selection = ComparisonSelection(
        benchmark_id=benchmark.benchmark_id, sort=["cost:asc", "mean_score:desc"]
    )
    epoch = await authorization_epoch(session)
    assert len(await register_comparisons(session, PRINCIPAL, [selection], epoch)) == 1
    renewed = await renew_comparisons(
        session, PRINCIPAL, [selection.request_key()], epoch
    )
    assert [item["request_key"] for item in renewed] == [selection.request_key()]
    document = await comparison_document(session, PRINCIPAL, selection)
    assert _names_of(document["page"]) == ["c", "b", "a"]
    rest = await _read(client, benchmark, sort="cost:asc,mean_score:desc")
    assert document["page"]["items"] == rest.json()["items"]
    leased: list[ComparisonSelection] = []

    async def capture(_source, _principal, chosen, **_kwargs):
        """Record the selection the preparer rebuilt from the stored row."""
        leased.append(chosen)
        return {"version": 1}

    monkeypatch.setattr(comparison_reads, "comparison_document", capture)
    factory = async_sessionmaker(
        bind=session.bind,
        expire_on_commit=False,
        autoflush=False,
        join_transaction_mode="create_savepoint",
    )
    assert await prepare_comparison_once(factory, AsyncMock(return_value=PRINCIPAL))
    assert leased == [selection]


def test_the_key_budget_is_checked_before_any_sort_item_is_parsed():
    """An oversized sort meets the existing 2048-byte refusal before its items are read,
    so a long list cannot spend parse time first."""
    items = [f"pass@{k}:asc" for k in range(1, 300)] + ["pass@1:asc"]
    with pytest.raises(ValidationError, match="2048"):
        ComparisonSelection(benchmark_id=UUID(int=1), sort=items)
