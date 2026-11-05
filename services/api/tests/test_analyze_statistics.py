"""The Analyze board's statistics: intervals, tests, ranks, task quality and the judge
pairing, over rows shaped as the stored-value query returns them."""

import math
import statistics
import warnings

import numpy as np
import pytest
from scipy import stats as scipy_stats

from ge_api.services.analyze_statistics import (
    TrialValue,
    benjamini_hochberg,
    compared_set,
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


def _covering(first, last):
    """Tasks `t<first>` to `t<last>`, as a run group's reward cells name them."""
    return {f"t{i:03d}" for i in range(first, last + 1)}


def test_three_complete_run_groups_are_the_compared_set_on_every_task():
    """With three or more complete run groups the set is theirs, as before; partial ones
    stay out however many tasks they share."""
    every = _covering(0, 9)
    cover = {
        "a": every,
        "b": every,
        "c": every,
        "d": _covering(0, 8),
        "e": _covering(0, 8),
    }
    assert compared_set(cover, ["a", "b", "c"]) == (["a", "b", "c"], sorted(every))


def test_a_sampled_board_compares_the_leading_run_groups_on_the_tasks_they_share():
    """No run group ran every task (RandomBench, production 2026-11-01: 227, 226, 225,
    then four near 25): three on 98 shared tasks beat six on the nine all six share."""
    cover = {
        "a": _covering(0, 99),
        "b": _covering(0, 98),
        "c": _covering(1, 99),
        **{k: _covering(0, 9) for k in ("d", "e", "f")},
    }
    assert compared_set(cover, []) == (["a", "b", "c"], sorted(_covering(1, 98)))


def test_no_three_run_groups_on_two_shared_tasks_keeps_the_complete_set():
    """When no leading three share two tasks, the complete run groups stay the set, so
    two of them keep their Holm-adjusted pair."""
    cover = {"a": _covering(0, 2), "b": _covering(0, 2), "c": _covering(2, 2)}
    assert compared_set(cover, ["a", "b"]) == (["a", "b"], sorted(_covering(0, 2)))


def test_a_tie_keeps_fewer_run_groups_on_more_shared_tasks():
    """Three on four tasks and four on three both score twelve; more tasks win."""
    cover = {k: _covering(0, 3) for k in ("a", "b", "c")} | {"d": _covering(0, 2)}
    assert compared_set(cover, []) == (["a", "b", "c"], sorted(_covering(0, 3)))


def test_length_bias_is_reward_against_output_tokens_on_five_trials():
    """Within each task, reward's correlation with the trial's output tokens, which
    every run records; a grader's findings dimension is not taken for a length."""
    rows = []
    for i in range(6):
        rows.append(TrialValue("c0", f"t{i // 2}", "reward", i / 10, f"r{i}"))
        rows.append(TrialValue("c0", f"t{i // 2}", "output_tokens", 1000 * i, f"r{i}"))
    bias = length_bias(rows)
    assert bias["n"] == 6 and bias["tasks"] == 3 and bias["rho"] == pytest.approx(1.0)
    assert length_bias(rows[:8]) is None
    findings = [
        TrialValue("c0", f"t{i}", key, value, f"r{i}")
        for i in range(6)
        for key, value in (("reward", i / 10), ("reward:findings", i))
    ]
    assert length_bias(findings) is None


def _document(configs, cells, cases, identity=None):
    """A stored board's rows (key to row id), tasks and cells, as `_document` writes
    them; `identity` adds an older model|agent|effort field the pairing must ignore."""
    recorded = {
        (t, k.removeprefix("reward:"))
        for _, t, k, m, _ in cells
        if k.startswith("reward:") and m is not None
    }
    return {
        "configurations": [
            {"key": k, "id": i, **({"identity": identity[k]} if identity else {})}
            for k, i in configs.items()
        ],
        "tasks": [
            {
                "task": f"o/{n}",
                "org": "o",
                "name": n,
                "case": c,
                "dimensions": sorted(d for t, d in recorded if t == n) if c else [],
            }
            for n, c in cases.items()
        ],
        "cells": [
            {"config": c, "task": f"o/{t}", "key": k, "mean": m, "n": n}
            for c, t, k, m, n in cells
        ],
    }


def _graded(task, dimension, rewards, n=1):
    """A task's reward cells and the cells of the one dimension its grader records."""
    return [
        (c, task, key, v, n)
        for c, v in rewards.items()
        for key in ("reward", f"reward:{dimension}")
    ]


IDENTITIES = {"c0": "m-a|codex|high", "c1": "m-b|codex|high", "c2": "m-c|codex|low"}


def test_judge_agreement_scores_two_graders_that_order_configurations_alike():
    """Two graders ranking three configurations alike on two cases agree fully."""
    first = {"c0": (0.9, 0.7), "c1": (0.5, 0.4), "c2": (0.1, 0.2)}
    second = {"c0": (0.8, 0.75), "c1": (0.55, 0.3), "c2": (0.2, 0.1)}
    values = [
        TrialValue(c, case, grader, v[i], "")
        for grader, rewards in (("recall", first), ("review", second))
        for c, v in rewards.items()
        for i, case in enumerate(("ge-a", "ge-b"))
    ]
    [pair] = judge_agreement(values)["pairs"]
    assert (pair["a"], pair["b"]) == ("recall", "review")
    assert pair["config_level"]["n"] == 3
    assert pair["config_level"]["kendall"] == pytest.approx(1.0)
    assert len(pair["cases"]) == 6 and pair["case_level"]["n"] == 6


def test_judge_pairs_cases_across_groups_by_case_and_identity():
    """Two tasks of one case pair across groups by model, agent and effort, each named
    by the dimension only its grader records; a task without a case is left out."""
    first = {"c0": 0.9, "c1": 0.5, "c2": 0.1}
    second = {"c0": 0.8, "c1": 0.55, "c2": 0.2}
    one = _document(
        IDENTITIES,
        _graded("ge-a", "recall", first) + [("c0", "loose", "reward", 1.0, 1)],
        {"ge-a": "ge-a", "loose": None},
    )
    two = _document(
        IDENTITIES, _graded("ge-a-other", "review", second), {"ge-a-other": "ge-a"}
    )
    values, used = _judge_values([one, two])
    assert {v.task for v in values} == {"ge-a"} and used == {0, 1}
    assert {v.key for v in values} == {"recall", "review"}
    [pair] = judge_agreement(values)["pairs"]
    assert pair["config_level"]["kendall"] == pytest.approx(1.0)


def test_a_value_keeps_the_case_of_the_board_that_supplied_it():
    """Two groups select versions of one family under different cases: its value pairs
    within the case of the board it came from, not that of the board read last."""
    recall = {"c0": 0.9, "c1": 0.5, "c2": 0.1}
    judged = {"c0": 0.8, "c1": 0.55, "c2": 0.2}
    one = _document(
        IDENTITIES,
        _graded("ge-a", "recall", recall, n=3) + _graded("judge", "review", judged),
        {"ge-a": "case-1", "judge": "case-1"},
    )
    two = _document(
        IDENTITIES,
        _graded("ge-a", "recall", dict.fromkeys(recall, 0.0)),
        {"ge-a": "case-2"},
    )
    values, used = _judge_values([one, two])
    assert {v.task for v in values} == {"case-1"} and used == {0}
    assert {v.config: v.value for v in values if v.key == "recall"} == pytest.approx(
        {IDENTITIES[c]: v for c, v in recall.items()}
    )


def test_a_value_is_named_by_the_dimensions_of_the_board_that_supplied_it():
    """A newer version recording one more dimension, on a board counting fewer trials,
    does not rename the value taken from the board counting more."""
    recall = {"c0": 0.9, "c1": 0.5, "c2": 0.1}
    judged = {"c0": 0.8, "c1": 0.55, "c2": 0.2}
    one = _document(
        IDENTITIES,
        _graded("ge-a", "recall", recall, n=3) + _graded("judge", "review", judged),
        {"ge-a": "case-1", "judge": "case-1"},
    )
    newer = _graded("ge-a", "recall", recall) + [
        (c, "ge-a", "reward:precision", 0.5, 1) for c in recall
    ]
    two = _document(IDENTITIES, newer, {"ge-a": "case-1"})
    values, used = _judge_values([one, two])
    assert {v.key for v in values} == {"recall", "review"} and used == {0}


def test_a_grader_is_told_apart_by_its_dimensions_not_its_name():
    """Any two graders pair; tasks recording the same dimensions are one grader, so a
    case holding only those pairs nothing."""
    one = _document(
        {"c0": "m-a|codex|high"}, _graded("x", "accuracy", {"c0": 0.5}), {"x": "k"}
    )
    two = _document(
        {"c0": "m-a|codex|high"}, _graded("y", "style", {"c0": 0.7}), {"y": "k"}
    )
    values, _ = _judge_values([one, two])
    assert sorted((v.key, v.value) for v in values) == [
        ("accuracy", 0.5),
        ("style", 0.7),
    ]
    same = _document(
        {"c0": "m-a|codex|high"}, _graded("z", "accuracy", {"c0": 0.6}), {"z": "k"}
    )
    assert _judge_values([one, same]) == ([], set())


def test_two_rows_of_one_group_stay_two_run_groups_in_the_pairing():
    """Two rows of one group are two run groups even when model, agent and effort match;
    each pairs only with its own row, by id, on another board."""
    one = _document(
        {"c0": "row-p1", "c1": "row-p2"},
        _graded("ge-a", "recall", {"c0": 0.9})
        + _graded("ge-a", "recall", {"c1": 0.3}, 3),
        {"ge-a": "ge-a"},
        identity={"c0": "m-a|codex|high", "c1": "m-a|codex|high"},
    )
    two = _document(
        {"c0": "row-p1"},
        _graded("ge-a-other", "review", {"c0": 0.5}),
        {"ge-a-other": "ge-a"},
        identity={"c0": "m-a|claude-code|high"},
    )
    values, _ = _judge_values([one, two])
    assert sorted((v.config, v.key, v.value) for v in values) == [
        ("row-p1", "recall", pytest.approx(0.9)),
        ("row-p1", "review", pytest.approx(0.5)),
    ]


def test_only_paired_values_reach_the_judge_statistics():
    """A configuration graded on one side only pairs with nothing, so its value is
    left out with its board, which the judge row's provenance does not cover."""
    one = _document(
        {"c0": "m-a|codex|high", "c1": "m-b|codex|high"},
        _graded("ge-a", "recall", {"c0": 0.9, "c1": 0.4}),
        {"ge-a": "ge-a"},
    )
    two = _document(
        {"c0": "m-a|codex|high"},
        _graded("ge-a-other", "review", {"c0": 0.5}),
        {"ge-a-other": "ge-a"},
    )
    values, _ = _judge_values([one, two])
    assert {v.config for v in values} == {"m-a|codex|high"}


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


def test_a_compared_pair_is_tested_on_the_tasks_the_whole_compared_set_shares():
    """c0 and c1 also ran t4, which c2 did not: their Holm-adjusted row counts t0 to t3,
    as the omnibus does, while c3, outside the set, keeps every task it shares."""
    values = [v for v in _values() if not (v.config == "c2" and v.task == "t4")]
    stats = group_statistics(values, list(REWARDS), ["c0", "c1", "c2"])
    rows = {(r["a"], r["b"]): r for r in stats["pairs"]}
    assert stats["omnibus"]["tasks"] == 4
    assert rows[("c0", "c1")]["n"] == 4 and "p_holm" in rows[("c0", "c1")]
    assert rows[("c0", "c3")]["n"] == 5 and "p_holm" not in rows[("c0", "c3")]


#: Production writes `TrialValue(config key, "org/name", key, value, trial uuid)`
#: (`_trial_values` in analyze_stats; raw.json of the 2026-11-03 audit shows the rows).
GROUPS = ["cd534c241", "c3f461fdc", "c6cec51f5", "c8a1f0b27", "c0d94e5a3"]
LEVELS = [0.9, 0.7, 0.5, 0.3, 0.1]


def _scored(by_group, groups=GROUPS):
    """Reward rows for `{group: {task: reward}}` with production-shaped ids."""
    return [
        TrialValue(g, f"dev-admin/{t}", "reward", v, f"{g}-{t}-0")
        for g in groups
        for t, v in by_group[g].items()
    ]


def test_discrimination_needs_spread_and_is_graded_by_significance():
    """A saturated row or one differing by 1e-12 has no discrimination (main stored
    a correlation for both); an agreeing task is significant, a shuffled one not."""
    tasks = {f"good{i}": [v + 0.01 * i for v in LEVELS] for i in range(6)}
    tasks["noise"] = [0.5, 0.9, 0.1, 0.7, 0.3]
    tasks["flat"] = [0.5, 0.5, 0.5, 0.5, 0.5 + 1e-12]
    tasks["saturated"] = [1.0, 1.0, 1.0, 0.9, 0.95]
    by_group = {g: {t: v[i] for t, v in tasks.items()} for i, g in enumerate(GROUPS)}
    out = group_statistics(_scored(by_group), GROUPS, GROUPS)
    rows = {t["task"].split("/")[1]: t for t in out["tasks"]}
    assert rows["flat"]["discrimination"] is None
    assert rows["saturated"]["discrimination"] is None
    assert rows["good1"]["discrimination_significant"] is True
    assert rows["noise"]["discrimination"] is not None
    assert rows["noise"]["discrimination_significant"] is False


def test_benjamini_hochberg_adjusts_in_input_order():
    """BH multiplies the k-th smallest p by m / k and keeps the running minimum."""
    assert benjamini_hochberg([0.01, 0.04, 0.03]) == pytest.approx([0.03, 0.04, 0.04])


def test_task_pairs_are_marked_duplicates_only_when_significant_for_the_group_count():
    """Three run groups reach r >= 0.9 by chance and are not marked; the board states
    how many such pairs chance gives. Eight run groups in step are marked."""
    few = ["cd534c241", "c3f461fdc", "c6cec51f5"]
    rows = {
        "a": [0.9, 0.5, 0.1],
        "b": [0.8, 0.55, 0.2],
        "c": [0.2, 0.9, 0.3],
    }
    by_group = {g: {t: v[i] for t, v in rows.items()} for i, g in enumerate(few)}
    marks = group_statistics(_scored(by_group, few), few, few)["task_corr_marks"]
    assert marks["marks"] == [] and marks["groups"] == 3
    assert marks["chance"] > 0
    many = [f"c{i:08x}" for i in range(8)]
    wide = {
        f"t{k}": [0.1 * i + 0.002 * ((i * (k + 3)) % 5) for i in range(8)]
        for k in range(4)
    }
    by_many = {g: {t: v[i] for t, v in wide.items()} for i, g in enumerate(many)}
    marked = group_statistics(_scored(by_many, many), many, many)["task_corr_marks"]
    assert len(marked["marks"]) == 6 and marked["groups"] == 8


def test_two_tasks_five_groups_scored_alike_are_not_marked_duplicates():
    """Five groups score two tasks 1, 1, 0, 0, 0: a t test reads r = 1 as p = 0, but 12
    of the 120 orderings of the groups give that pattern too, so it is not marked."""
    rows = {"a": [1.0, 1.0, 0.0, 0.0, 0.0], "b": [1.0, 1.0, 0.0, 0.0, 0.0]}
    by_group = {g: {t: v[i] for t, v in rows.items()} for i, g in enumerate(GROUPS)}
    marks = group_statistics(_scored(by_group), GROUPS, GROUPS)["task_corr_marks"]
    assert marks["pairs"] == 1 and marks["marks"] == []
    assert marks["chance"] == pytest.approx(0.1)


def test_eight_groups_do_not_call_two_tasks_one_group_alone_solved_duplicates():
    """Two tasks only c0 of eight solved read r = 1 and p = 0 to a t test; only 1 in 8
    orderings of the groups puts the solve on the same group, so they are not marked."""
    many = [f"c{i:08x}" for i in range(8)]
    rows = {
        "a": [1.0] + [0.0] * 7,
        "b": [1.0] + [0.0] * 7,
        "c": [0.1 * i for i in range(8)],
    }
    by_group = {g: {t: v[i] for t, v in rows.items()} for i, g in enumerate(many)}
    marks = group_statistics(_scored(by_group, many), many, many)["task_corr_marks"]
    assert marks["marks"] == []
    # Chance gives that pair r = 1 one time in eight; a smooth t tail put it at 0.001.
    assert marks["chance"] == pytest.approx(1 / 8, abs=0.03)


def test_eight_groups_hold_two_balanced_rows_to_a_two_sided_floor():
    """Two tasks eight groups score 1, 1, 1, 1, 0, 0, 0, 0 alike: 1 in 70 orderings
    match them and 1 in 70 mirror them (r = -1), so p is 2/70 and survives no BH."""
    many = [f"c{i:08x}" for i in range(8)]
    rows = {
        "a": [1.0, 1.0, 1.0, 1.0, 0.0, 0.0, 0.0, 0.0],
        "b": [1.0, 1.0, 1.0, 1.0, 0.0, 0.0, 0.0, 0.0],
        "c": [0.1, 0.9, 0.2, 0.8, 0.3, 0.7, 0.4, 0.6],
    }
    by_group = {g: {t: v[i] for t, v in rows.items()} for i, g in enumerate(many)}
    marks = group_statistics(_scored(by_group, many), many, many)["task_corr_marks"]
    assert marks["pairs"] == 3 and marks["marks"] == []


def test_eight_groups_mark_a_real_duplicate_among_forty_tasks():
    """Two tasks eight groups score in step, among 38 random ones: the pair holds after
    correcting across 780 pairs, which needs a p under 0.05 / 780."""
    many = [f"c{i:08x}" for i in range(8)]
    rng = np.random.default_rng(7)
    rows = {f"n{t}": rng.random(8).round(3).tolist() for t in range(38)}
    rows["dup1"] = [0.05 + 0.11 * i for i in range(8)]
    rows["dup2"] = [0.06 + 0.11 * i + 0.003 * (i % 2) for i in range(8)]
    by_group = {g: {t: v[i] for t, v in rows.items()} for i, g in enumerate(many)}
    marks = group_statistics(_scored(by_group, many), many, many)["task_corr_marks"]
    assert ["dev-admin/dup1", "dev-admin/dup2"] in marks["marks"]


def test_a_pair_of_equal_differences_stores_no_t_p_and_joins_holm_by_its_sign_test():
    """c0 beats c1 by exactly 0.5 on six tasks: no t p, and the pair joins the Holm
    family with its sign test p, 2 / 2**6."""
    values = [
        TrialValue(
            g, f"dev-admin/t{i}", "reward", v + (0.04 * i if j == 2 else 0), f"{g}-{i}"
        )
        for j, (g, v) in enumerate(zip(GROUPS[:3], [1.0, 0.5, 0.25], strict=True))
        for i in range(6)
    ]
    out = group_statistics(values, GROUPS[:3], GROUPS[:3])
    flat = next(p for p in out["pairs"] if (p["a"], p["b"]) == (GROUPS[0], GROUPS[1]))
    assert flat["p_t"] is None and flat["n"] == 6
    assert flat["p_sign"] == pytest.approx(2 / 2**6) and flat["p_holm"] is not None
    assert out["omnibus"]["holm_family"] == 3
    same = group_statistics(
        [
            TrialValue(g, f"o/t{i}", "reward", 0.5, f"{g}-{i}")
            for g in GROUPS[:3]
            for i in range(3)
        ],
        GROUPS[:3],
        GROUPS[:3],
    )
    assert next(p for p in same["pairs"])["p_t"] == 1.0


def test_a_group_behind_the_leader_by_a_constant_gap_is_its_own_tier():
    """c1 trails c0 by 0.5 on all ten tasks: its sign test (2 / 2**10) separates it from
    the leader, where leaving it out of the Holm family read it as no different."""
    values = [
        TrialValue(
            g, f"dev-admin/t{i}", "reward", v + (0.04 * i if j == 2 else 0), f"{g}-{i}"
        )
        for j, (g, v) in enumerate(zip(GROUPS[:3], [1.0, 0.5, 0.25], strict=True))
        for i in range(10)
    ]
    tiers = group_statistics(values, GROUPS[:3], GROUPS[:3])["tiers"]
    assert tiers[GROUPS[1]] != tiers[GROUPS[0]]


def test_a_tail_of_one_value_is_flagged_flat():
    """Half the attempts at 0 make the worst 20% all zeros: flat. Spread: not."""
    zeros = {f"t{i}": 0.0 if i < 5 else 0.5 + 0.05 * i for i in range(10)}
    spread = {f"t{i}": 0.1 * i for i in range(10)}
    by_group = {g: zeros if i % 2 else spread for i, g in enumerate(GROUPS)}
    out = group_statistics(_scored(by_group), GROUPS, GROUPS)["config"]
    assert out[GROUPS[1]]["cvar20_flat"] is True
    assert out[GROUPS[0]]["cvar20_flat"] is False


def test_length_bias_reads_only_the_trials_a_judge_graded():
    """A judge's length bias leaves out trials a deterministic grader scored, whose
    reward rising with length says nothing of the judge; each point names its group."""
    rows = []
    for t in range(3):
        for j in range(4):
            trial, config = f"{t}-{j}", f"c{j % 2}"
            judged = j < 2 or t == 0
            reward = (0.2 * j) if judged else (1 - 0.2 * j)
            rows += [
                TrialValue(config, f"dev-admin/t{t}", "reward", reward, trial),
                TrialValue(config, f"dev-admin/t{t}", "output_tokens", 100 * j, trial),
            ]
    judged = {f"0-{j}" for j in range(4)} | {f"{t}-{j}" for t in (1, 2) for j in (0, 1)}
    bias = length_bias(rows, judged)
    assert (bias["n"], bias["tasks"]) == (8, 3) and bias["rho"] == pytest.approx(1.0)
    assert {p[2] for p in bias["points"]} == {"c0", "c1"}
    assert length_bias(rows)["rho"] < 1


def test_length_bias_ranks_tokens_inside_each_task_and_clusters_p_by_task():
    """Harder tasks take more tokens and score lower, so pooled ranks run negative;
    inside each task longer runs score higher, which the board reads, p over tasks."""
    # The 0.025 swaps two trials' ranks in some tasks, so the tasks do not all agree.
    noise = [0.0, 0.025, -0.024, 0.002]
    rows = []
    for t in range(8):
        for j in range(4):
            trial = f"{t}-{j}"
            reward = 0.9 - 0.1 * t + 0.02 * j + noise[(t + j) % 4]
            rows += [
                TrialValue("c0", f"dev-admin/t{t}", "reward", reward, trial),
                TrialValue(
                    "c0",
                    f"dev-admin/t{t}",
                    "output_tokens",
                    1000 * (t + 1) + 10 * j,
                    trial,
                ),
            ]
    bias = length_bias(rows)
    pooled = scipy_stats.spearmanr(
        [r.value for r in rows if r.key == "output_tokens"],
        [r.value for r in rows if r.key == "reward"],
    )[0]
    assert pooled < -0.5 and bias["rho"] > 0.5
    assert bias["p"] < 0.05 and bias["tasks"] == 8 and bias["n"] == 32


def test_length_bias_takes_rho_over_tasks_whose_trials_differ_in_length():
    """A task whose four trials all wrote 500 tokens has no length ranks; its rewards
    no longer dilute rho, which matches the board without that task."""
    rows = []
    for t in range(6):
        for j in range(4):
            trial = f"{t}-{j}"
            rows += [
                TrialValue("c0", f"dev-admin/t{t}", "reward", 0.5 + 0.1 * j, trial),
                TrialValue("c0", f"dev-admin/t{t}", "output_tokens", 900 + j, trial),
            ]
    alone = length_bias(rows)
    for j, reward in enumerate([0.0, 1.0, 0.0, 1.0]):
        rows += [
            TrialValue("c0", "dev-admin/same", "reward", reward, f"s-{j}"),
            TrialValue("c0", "dev-admin/same", "output_tokens", 500, f"s-{j}"),
        ]
    bias = length_bias(rows)
    assert bias["rho"] == pytest.approx(alone["rho"])
    # The label's counts describe one sample: the 24 trials in the 6 ranked tasks.
    assert (bias["n"], bias["tasks"]) == (24, 6)


def test_length_bias_ranks_rewards_as_well_as_tokens_inside_each_task():
    """Rewards that rise with tokens but unevenly (0, 0.01, 1) are a rank correlation
    of 1; ranking tokens against raw rewards read about 0.87."""
    rows = []
    for t, rewards in enumerate([[0.0, 0.01, 1.0], [0.0, 0.02, 0.9]]):
        for j, reward in enumerate(rewards):
            rows += [
                TrialValue("c0", f"dev-admin/t{t}", "reward", reward, f"{t}-{j}"),
                TrialValue(
                    "c0", f"dev-admin/t{t}", "output_tokens", 900 + j, f"{t}-{j}"
                ),
            ]
    assert length_bias(rows)["rho"] == pytest.approx(1.0)


def test_length_bias_needs_five_ranked_trials_after_same_length_tasks_drop():
    """Two tasks of two trials each and one single-trial task make five points but
    four ranked trials, below the five the statistic needs."""
    rows = []
    for t, (tokens, rewards) in enumerate(
        [([900, 950], [0.2, 0.6]), ([800, 990], [0.1, 0.9]), ([700], [0.5])]
    ):
        for j, (tok, reward) in enumerate(zip(tokens, rewards, strict=True)):
            rows += [
                TrialValue("c0", f"dev-admin/t{t}", "reward", reward, f"{t}-{j}"),
                TrialValue("c0", f"dev-admin/t{t}", "output_tokens", tok, f"{t}-{j}"),
            ]
    assert length_bias(rows) is None


def test_rasch_stores_how_many_tasks_place_each_group():
    """A group on one scored task stores tasks = 1 beside four that ran twenty, so the
    card can say so; four groups close together are not flagged for it."""
    tasks = [f"t{i}" for i in range(20)]
    cells = {
        (g, t): level + (0.05 if i % 2 else -0.05)
        for g, level in zip(GROUPS[:4], [0.52, 0.5, 0.49, 0.48], strict=True)
        for i, t in enumerate(tasks)
    }
    cells[(GROUPS[4], "t0")] = 1.0
    ability, _ = rasch(cells, GROUPS, tasks)
    assert ability[GROUPS[4]]["tasks"] == 1
    assert [ability[g]["tasks"] for g in GROUPS[:4]] == [20, 20, 20, 20]
