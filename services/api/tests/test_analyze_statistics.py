"""The Analyze board's statistics: intervals, tests, ranks, task quality and the judge
pairing, over rows shaped as the stored-value query returns them."""

import math
import statistics
import warnings

import pytest
from scipy import stats as scipy_stats

from ge_api.services.analyze_statistics import (
    TrialValue,
    group_statistics,
    holm,
    judge_agreement,
    length_bias,
    rasch,
)
from ge_api.services.analyze_stats import _judge_values

#: Four configurations over five tasks, one attempt each: c0 best, c3 worst.
REWARDS = {
    "c0": [1.0, 0.9, 0.95, 0.8, 0.92],
    "c1": [0.7, 0.6, 0.9, 0.5, 0.65],
    "c2": [0.4, 0.5, 0.92, 0.3, 0.45],
    "c3": [0.1, 0.2, 0.91, 0.0, 0.15],
}
TASKS = ["t0", "t1", "t2", "t3", "t4"]


def _values(rewards=REWARDS, attempts=1):
    """Reward rows, one per configuration, task and attempt."""
    return [
        TrialValue(config, task, "reward", value, f"{config}-{task}-{n}")
        for config, values in rewards.items()
        for task, value in zip(TASKS, values, strict=True)
        for n in range(attempts)
    ]


def test_holm_steps_down_and_keeps_input_order():
    """Holm multiplies the k-th smallest p by (m - k + 1), monotone, capped at 1."""
    assert holm([0.01, 0.04, 0.03]) == pytest.approx([0.03, 0.06, 0.06])
    assert holm([0.5, 0.9]) == pytest.approx([1.0, 1.0])


def test_one_attempt_per_task_uses_clopper_pearson_and_ranks_the_field():
    """With K = 1 the pass rate interval is exact over tasks, and the complete field
    gets an omnibus test, rank intervals and Holm tiers."""
    stats = group_statistics(_values(), list(REWARDS), list(REWARDS))
    best = stats["config"]["c0"]
    assert best["n"] == 5 and best["k_max"] == 1
    assert best["mean"] == pytest.approx(sum(REWARDS["c0"]) / 5)
    assert best["pass"]["0.5"]["ci_method"] == "Clopper-Pearson over tasks"
    assert best["pass"]["0.5"]["pass1"] == 1.0
    assert "pass_at_k" not in best["pass"]["0.5"]
    assert stats["omnibus"]["configs"] == 4 and stats["omnibus"]["tasks"] == 5
    assert stats["ranks"]["c0"]["point"] == 1 and stats["tiers"]["c0"] == 1
    assert stats["omnibus"]["holm_family"] == 6
    pair = next(p for p in stats["pairs"] if (p["a"], p["b"]) == ("c0", "c3"))
    back = next(p for p in stats["pairs"] if (p["a"], p["b"]) == ("c3", "c0"))
    assert pair["delta"] == pytest.approx(-back["delta"])
    assert pair["p_holm"] == back["p_holm"]


def test_saturated_task_is_flagged_and_fit_is_deterministic():
    """t2 sits above 0.9 for everyone: saturated. A rerun stores identical values."""
    first = group_statistics(_values(), list(REWARDS), list(REWARDS))
    saturated = {t["task"] for t in first["tasks"] if t["saturated"]}
    assert saturated == {"t2"}
    assert first == group_statistics(_values(), list(REWARDS), list(REWARDS))
    assert set(first["irt_ability"]) == set(REWARDS)


def test_rasch_standard_errors_count_the_coupling_between_ability_and_difficulty():
    """One 0.5 cell at ridge 0.05: the inverse penalised Hessian gives 3.30, where the
    diagonal alone would give 1.83."""
    ability, difficulty = rasch({("c0", "t0"): 0.5}, ["c0"], ["t0"])
    expected = math.sqrt(0.3 / (0.3**2 - 0.25**2))
    assert ability["c0"]["se"] == pytest.approx(expected, rel=1e-6)
    assert difficulty["t0"]["se"] == pytest.approx(expected, rel=1e-6)


def test_repeated_attempts_add_pass_at_k_and_reliability():
    """K >= 2 attempts per task switch on pass@k, pass^k, ICC and the bootstrap."""
    stats = group_statistics(_values(attempts=3), list(REWARDS), list(REWARDS))
    entry = stats["config"]["c1"]["pass"]["0.5"]
    assert entry["ci_method"] == "bootstrap over tasks"
    assert entry["k"] == 3 and set(entry["pass_at_k"]) == {"1", "2", "3"}
    assert stats["config"]["c1"]["run_sd"] == pytest.approx(0.0, abs=1e-12)
    assert entry["consistency"] == 1.0
    assert stats["config"]["c1"]["stable_share"] == pytest.approx(0.2)


def test_uneven_repeats_with_a_negative_icc_keep_every_attempt_effective():
    """Ten split attempts on one task and one on another give an ICC below zero, which
    adds no clustering penalty, so each task counts its attempts in full."""
    values = [
        TrialValue("c0", "t0", "reward", float(n % 2), f"c0-t0-{n}") for n in range(10)
    ] + [TrialValue("c0", "t1", "reward", 0.5, "c0-t1-0")]
    record = group_statistics(values, ["c0"], ["c0"])["config"]["c0"]
    assert record["icc"] < 0
    assert record["effective_attempts"] == pytest.approx(5.5)


def test_incomplete_configuration_is_described_but_not_ranked():
    """A configuration missing tasks keeps its own record and pairs, not a rank."""
    values = _values() + [
        TrialValue("c4", task, "reward", 0.5, f"c4-{task}") for task in TASKS[:2]
    ]
    stats = group_statistics(values, [*REWARDS, "c4"], list(REWARDS))
    assert stats["config"]["c4"]["n"] == 2
    assert "c4" not in stats["ranks"]
    assert any(p["a"] == "c4" for p in stats["pairs"])


def test_length_bias_needs_a_findings_count_on_five_trials():
    """Reward's rank correlation with the findings count, per grader's own key."""
    rows = []
    for i in range(6):
        rows.append(TrialValue("c0", f"t{i}", "reward", i / 10, f"r{i}"))
        rows.append(TrialValue("c0", f"t{i}", "submitted_findings", i, f"r{i}"))
    bias = length_bias(rows)
    assert bias["n"] == 6 and bias["spearman"] == pytest.approx(1.0)
    assert length_bias(rows[:8]) is None


def _document(configs, cells, cases):
    """A stored board document's configurations, tasks and cells, as `_document`
    writes them."""
    return {
        "configurations": [{"key": k, "identity": i} for k, i in configs.items()],
        "tasks": [
            {"task": f"o/{n}", "org": "o", "name": n, "case": c}
            for n, c in cases.items()
        ],
        "cells": [
            {"config": c, "task": f"o/{t}", "key": k, "mean": m, "n": n}
            for c, t, k, m, n in cells
        ],
    }


def test_judge_agreement_scores_a_judge_that_orders_configurations_like_the_key():
    """Three configurations judged in the answer key's order agree fully."""
    recall = {"c0": (0.9, 0.7), "c1": (0.5, 0.4), "c2": (0.1, 0.2)}
    judged = {"c0": (0.8, 0.75), "c1": (0.55, 0.3), "c2": (0.2, 0.1)}
    cases = ("ge-a", "ge-b")
    key_values = [
        TrialValue(c, case, "weighted_recall", v[i], "")
        for c, v in recall.items()
        for i, case in enumerate(cases)
    ]
    judge_values = [
        TrialValue(c, case, key, v[i], "")
        for c, v in judged.items()
        for i, case in enumerate(cases)
        for key in ("reward", "judge:known_issues")
    ]
    result = judge_agreement(key_values, judge_values)
    assert result["recall_key"] == "weighted_recall"
    assert set(result["criteria"]) == {"reward", "judge:known_issues"}
    level = result["criteria"]["reward"]["config_level"]
    assert level["n"] == 3 and level["kendall"] == pytest.approx(1.0)
    assert len(result["criteria"]["reward"]["cases"]) == 6
    assert result["criteria"]["reward"]["case_level"]["n"] == 6


def test_each_judge_criterion_pairs_with_the_recall_of_its_own_cases():
    """Criteria graded on different cases compare against the key's recall on those
    cases, not on whichever criterion was paired last."""
    key_values = [
        TrialValue(c, case, "weighted_recall", value, "")
        for c in ("c0", "c1", "c2")
        for case, value in (("ge-a", 1.0), ("ge-b", 0.0))
    ]
    judge_values = [
        TrialValue(c, case, key, 0.5, "")
        for c in ("c0", "c1", "c2")
        for case, key in (("ge-a", "judge:known_issues"), ("ge-b", "judge:validity"))
    ]
    configs = judge_agreement(key_values, judge_values)["configs"]
    assert [c["recall"] for c in configs] == [
        {"judge:known_issues": 1.0, "judge:validity": 0.0}
    ] * 3


def test_judge_pairs_cases_across_groups_by_case_and_identity():
    """Answer-key and judge tasks of one case pair across groups by model, agent and
    effort; a task without a case is left out."""
    identities = {"c0": "m-a|codex|high", "c1": "m-b|codex|high", "c2": "m-c|codex|low"}
    recall = {"c0": (0.9, 0.7), "c1": (0.5, 0.4), "c2": (0.1, 0.2)}
    judged = {"c0": (0.8, 0.75), "c1": (0.55, 0.3), "c2": (0.2, 0.1)}
    key_group = _document(
        identities,
        [
            (c, task, "weighted_recall", v[i], 1)
            for c, v in recall.items()
            for i, task in enumerate(("ge-a", "ge-b"))
        ]
        + [("c0", "loose", "weighted_recall", 1.0, 1)],
        {"ge-a": "ge-a", "ge-b": "ge-b", "loose": None},
    )
    judge_group = _document(
        identities,
        [
            (c, f"{task}-llm-judge", key, v[i], 1)
            for c, v in judged.items()
            for i, task in enumerate(("ge-a", "ge-b"))
            for key in ("reward", "judge:known_issues")
        ],
        {"ge-a-llm-judge": "ge-a", "ge-b-llm-judge": "ge-b"},
    )
    key_values, judge_values, _ = _judge_values([key_group, judge_group])
    assert {v.task for v in key_values} == {"ge-a", "ge-b"}
    result = judge_agreement(key_values, judge_values)
    assert result["recall_key"] == "weighted_recall"
    assert set(result["criteria"]) == {"reward", "judge:known_issues"}
    level = result["criteria"]["reward"]["config_level"]
    assert level["n"] == 3 and level["kendall"] == pytest.approx(1.0)
    assert len(result["criteria"]["reward"]["cases"]) == 6
    assert result["criteria"]["reward"]["case_level"]["n"] == 6


def test_rows_of_one_group_sharing_the_pairing_key_pool_by_trial_count():
    """Two rows of one group that differ only outside model, agent and effort (their
    provider, say) count as one judge configuration; neither replaces the other."""
    key_group = _document(
        {"c0": "m-a|codex|high", "c1": "m-a|codex|high"},
        [
            ("c0", "ge-a", "weighted_recall", 0.9, 1),
            ("c1", "ge-a", "weighted_recall", 0.3, 3),
        ],
        {"ge-a": "ge-a"},
    )
    judge_group = _document(
        {"c0": "m-a|codex|high"},
        [("c0", "ge-a-llm-judge", "judge:known_issues", 0.5, 1)],
        {"ge-a-llm-judge": "ge-a"},
    )
    [value], _, _ = _judge_values([key_group, judge_group])
    assert value.value == pytest.approx((0.9 * 1 + 0.3 * 3) / 4)


def test_only_paired_values_reach_the_judge_statistics():
    """A configuration or case on one side only pairs with nothing, so its value is
    left out with its board, which the judge row's provenance does not cover."""
    key_group = _document(
        {"c0": "m-a|codex|high", "c1": "m-b|codex|high"},
        [
            ("c0", "ge-a", "weighted_recall", 0.9, 1),
            ("c1", "ge-a", "weighted_recall", 0.4, 1),
        ],
        {"ge-a": "ge-a"},
    )
    judge_group = _document(
        {"c0": "m-a|codex|high"},
        [("c0", "ge-a-llm-judge", "judge:known_issues", 0.5, 1)],
        {"ge-a-llm-judge": "ge-a"},
    )
    key_values, judge_values, _ = _judge_values([key_group, judge_group])
    assert {v.config for v in key_values} == {"m-a|codex|high"}
    assert {v.config for v in judge_values} == {"m-a|codex|high"}


def test_an_answer_key_tasks_own_recall_criteria_keep_it_on_the_key_side():
    """An answer-key task scores each known bug as an agent `recall` criterion, so it
    has `judge:` cells too; recording weighted recall keeps it on the key side."""
    key_group = _document(
        {"c0": "m-a|codex|high"},
        [
            ("c0", "ge-a", "weighted_recall", 0.5, 1),
            ("c0", "ge-a", "judge:vo-t05-k06", 0.0, 1),
        ],
        {"ge-a": "ge-a"},
    )
    judge_group = _document(
        {"c0": "m-a|codex|high"},
        [("c0", "ge-a-llm-judge", "judge:known_issues", 0.8, 1)],
        {"ge-a-llm-judge": "ge-a"},
    )
    key_values, judge_values, _ = _judge_values([key_group, judge_group])
    assert [(v.key, v.value) for v in key_values] == [("weighted_recall", 0.5)]
    assert [v.key for v in judge_values] == ["judge:known_issues"]


def test_one_attempt_per_task_carries_no_stability_values():
    """A single attempt per task says nothing about consistency or stable solves."""
    best = group_statistics(_values(), list(REWARDS), list(REWARDS))["config"]["c0"]
    assert best["pass"]["0.5"]["consistency"] is None
    assert best["stable_share"] is None


def test_paired_gap_uses_student_t_for_its_interval_and_detectable_gap():
    """The gap's interval and smallest detectable gap use t at n - 1 degrees of
    freedom; no detectable yes/no or percentile bootstrap interval is stored."""
    stats = group_statistics(_values(), list(REWARDS), list(REWARDS))
    pair = next(p for p in stats["pairs"] if (p["a"], p["b"]) == ("c0", "c1"))
    d = [a - b for a, b in zip(REWARDS["c0"], REWARDS["c1"], strict=True)]
    n, se = len(d), statistics.stdev(d) / math.sqrt(len(d))
    half = scipy_stats.t.ppf(0.975, n - 1) * se
    assert pair["ci_low"] == pytest.approx(statistics.mean(d) - half)
    assert pair["ci_high"] == pytest.approx(statistics.mean(d) + half)
    mde = (scipy_stats.t.ppf(0.975, n - 1) + scipy_stats.t.ppf(0.8, n - 1)) * se
    assert pair["mde"] == pytest.approx(mde)
    assert not {"detectable", "boot_low", "boot_high"} & set(pair)


def test_a_task_every_configuration_scored_alike_stores_no_correlation_quietly():
    """A constant task row has no correlation: stored as None, with no numpy warning."""
    rewards = {c: [v[0], v[1], 0.5, v[3], v[4]] for c, v in REWARDS.items()}
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        out = group_statistics(_values(rewards), list(rewards), list(rewards))
    assert {
        p["r"]
        for p in out["task_corr"]
        if "t2" in (p["a"], p["b"]) and p["a"] != p["b"]
    } == {None}


def test_one_shared_task_stores_no_task_quality_instead_of_failing():
    """Three complete configurations on one task leave no task correlation to store."""
    rewards = {c: [v[0]] for c, v in REWARDS.items()}
    values = [
        TrialValue(c, "t0", "reward", v[0], f"{c}-t0") for c, v in rewards.items()
    ]
    out = group_statistics(values, list(rewards), list(rewards))
    assert out["tasks"] == [] and out["task_corr"] == []
