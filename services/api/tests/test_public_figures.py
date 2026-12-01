"""A public figure keeps its digits where four decimals would lose them: a positive cost
under $0.00005 is never published as zero, and a large token count is never trimmed."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from ge_api.services import public_benchmarks
from ge_core.task_taxonomy import TaxonomyAxis


def _bare_row(item: object) -> SimpleNamespace:
    """A bare leaderboard row, so these tests read only the fields they assert."""
    return SimpleNamespace(model="m", harness="h", reasoning="r", unfinished=False)


@pytest.fixture(autouse=True)
def _row(monkeypatch):
    """Stand a bare leaderboard row in for the one a database would read."""
    # Review finding (PR for #2007, stubbed row shape) does not hold: these tests read
    # only the figures, never the row.
    monkeypatch.setattr(public_benchmarks, "_public_row", _bare_row)


@pytest.mark.parametrize(
    ("value", "published"),
    [
        (None, None),
        (0, 0),
        (0.0000123, 1.23e-05),
        (0.0000123456, 1.23456e-05),
        (0.000012345678, 1.23457e-05),
        (0.00007, 7e-05),
        (0.00012345, 0.0001),
        (0.1 + 0.2, 0.3),
        (12345678.5, 12345678.5),
    ],
)
def test_a_figure_keeps_four_decimals_or_its_digits_when_four_would_lose_them(
    value, published
):
    """Fails if a small figure rounds to 0 or 0.0001, or a large one loses digits."""
    assert public_benchmarks._rounded(value) == published


@pytest.mark.parametrize(
    ("value", "published"),
    [(-0.0000123, -1.23e-05), (-0.0, 0.0), (0.1 + 0.2 - 0.3, 0.0), (-1e-17, 0.0)],
)
def test_a_negative_or_noise_figure_keeps_its_digits_and_no_minus_zero(
    value, published
):
    """Fails if a small negative loses its digits, or a zero publishes as -0.0 or as
    float noise."""
    figure = public_benchmarks._rounded(value)
    assert figure == published
    assert str(figure) == str(published)


def test_a_group_with_a_tiny_cost_keeps_it_in_its_measures_row():
    """Fails if `measures` publishes a tiny cost as 0, or trims a token round."""
    configs = [
        {"config": "c", "key": "cost_usd", "value": 1.2e-05, "median": 3.4e-05, "n": 2}
        | {"mean": 1.2e-05, "sd": 1e-06, "ci_low": 1.1e-05, "ci_high": 1.3e-05}
    ]
    rounds = [
        {"config": "c", "key": "input_tokens", "total": 12345678.5, "tasks": 2}
        | {"retried": 0.0, "retried_tasks": 0}
    ]
    part = public_benchmarks._measures(
        configs, rounds, ["c"], ["g"], [SimpleNamespace(covered_tasks=2)]
    )
    cost = next(m for m in part.rows[0].measures if m.key == "cost_usd")
    assert (cost.value, cost.median) == (1.2e-05, 3.4e-05)
    assert part.rows[0].rounds[0].total == 12345678.5


def test_public_measures_drop_retired_keys_but_keep_the_remaining_figures():
    """A removed key must not return even when an older board still has its value."""
    remaining = {
        "reward",
        "cost_usd",
        "wall_seconds",
        "input_tokens",
        "output_tokens",
        "cached_tokens",
        "reasoning_tokens",
    }
    retired = {
        "cache_write_tokens",
        "uncached_input_tokens",
        "thinking_share",
        "cache_hit_rate",
    }
    configs = [
        {"config": "c", "key": key, "value": 2.0, "median": 2.0, "n": 1}
        for key in remaining | retired
    ]
    part = public_benchmarks._measures(
        configs, [], ["c"], ["g"], [SimpleNamespace(covered_tasks=1)]
    )
    assert {measure.key for measure in part.rows[0].measures} == remaining
    assert all(measure.value == 2.0 for measure in part.rows[0].measures)


def test_public_by_task_drops_retired_parts_but_keeps_the_other_measures():
    """Old cells cannot cause a retired by-task part to be written."""
    remaining = {
        "reward",
        "cost_usd",
        "wall_seconds",
        "input_tokens",
        "output_tokens",
        "cached_tokens",
        "reasoning_tokens",
    }
    retired = {
        "cache_write_tokens",
        "uncached_input_tokens",
        "thinking_share",
        "cache_hit_rate",
    }
    member = SimpleNamespace(task=SimpleNamespace(org="o", name="t"))
    cells = [
        {"key": key, "task": "o/t", "config": "c", "mean": 2.0, "n": 1}
        for key in remaining | retired
    ]
    parts = public_benchmarks._by_task(cells, ["c"], ["g"], [member])
    assert set(parts) == {f"bytask:{key}:0" for key in remaining}
    assert all(part.tasks[0].means == [2.0] for part in parts.values())


def test_landing_measures_fixture_matches_the_writer():
    """The public page's fixture must describe a row the writer can publish."""
    path = Path(__file__).parents[3] / "landing/tests/fixtures/public-measures-row.json"
    fixture = json.loads(path.read_text())
    assert [measure["key"] for measure in fixture["measures"]] == list(
        public_benchmarks.MEASURED
    )


def test_a_task_with_a_tiny_cost_keeps_it_in_its_by_task_mean():
    """Fails if `bytask:cost_usd` publishes a task's mean cost under $0.00005 as 0."""
    member = SimpleNamespace(task=SimpleNamespace(org="o", name="t"))
    cell = {"key": "cost_usd", "task": "o/t", "config": "c", "mean": 1.23e-05, "n": 2}
    part = public_benchmarks._by_task([cell], ["c"], ["g"], [member])
    assert part["bytask:cost_usd:0"].tasks[0].means == [1.23e-05]


def test_a_tiny_mean_reward_keeps_its_digits_in_the_analysis_part():
    """Fails if an analysis mean under 0.00005 publishes as 0."""
    sectors = {
        "axes": [
            {
                "axis": TaxonomyAxis.DOMAIN,
                "terms": [
                    {
                        "key": "d",
                        "tasks": 6,
                        "thin": False,
                        "task_keys": [f"o/t{n}" for n in range(6)],
                    }
                ],
                "cells": [
                    {"key": "reward", "term": "d", "config": "c", "mean": 3e-05}
                    | {"n_tasks": 6}
                ],
                "unlabelled": 0,
            }
        ],
        "cross": [],
    }
    part = public_benchmarks._analysis(sectors, ["c"], [object()])
    assert part is not None
    assert part.domains[0].means[0].mean == 3e-05
