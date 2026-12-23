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
    match_holm,
    pair,
    rasch,
)
from ge_api.services.analyze_stats import _judge_values, _with_intervals
from ge_api.services.metric_registry import MEDIAN_KEYS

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


def test_rasch_difficulty_errors_count_the_coupling_between_ability_and_difficulty():
    """One 0.5 cell at ridge 0.05: the inverse penalised Hessian gives 3.30, where the
    diagonal alone would give 1.83; one group has no average to differ from."""
    ability, difficulty = rasch({("c0", "t0"): 0.5}, ["c0"], ["t0"])
    expected = math.sqrt(0.3 / (0.3**2 - 0.25**2))
    assert difficulty["t0"]["se"] == pytest.approx(expected, rel=1e-6)
    assert ability["c0"]["ability"] == pytest.approx(0, abs=1e-6)
    assert ability["c0"]["se"] is None


def test_a_rasch_error_is_a_groups_error_against_the_group_average():
    """Two groups scoring 0.5 on one task: the task's own error moves both alike, so
    each group's distance from their average has variance 1 / (2 * (0.05 + 0.25))."""
    cells = {("c0", "t0"): 0.5, ("c1", "t0"): 0.5}
    ability, _ = rasch(cells, ["c0", "c1"], ["t0"])
    for group in ("c0", "c1"):
        assert ability[group]["se"] == pytest.approx(math.sqrt(1 / 0.6), rel=1e-6)


def test_repeated_attempts_add_pass_at_k_and_the_bootstrap():
    """K >= 2 attempts per task switch on pass@k, pass^k and the bootstrap."""
    stats = group_statistics(_values(attempts=3), list(REWARDS), list(REWARDS))
    entry = stats["config"]["c1"]["pass"]["0.5"]
    assert entry["ci_method"] == "bootstrap over tasks"
    assert entry["k"] == 3 and set(entry["pass_at_k"]) == {"1", "2", "3"}


def test_the_statistics_hold_nothing_only_a_removed_card_read():
    """STA-110 removed the reliability, paired-test, length-bias and task-correlation
    cards, so no figure only they drew is computed; pass@k's and the Gap card's stay."""
    stats = group_statistics(_values(attempts=3), list(REWARDS), list(REWARDS))
    assert not {"task_corr", "task_corr_marks", "length_bias", "stable_solve"} & set(
        stats
    )
    record = stats["config"]["c1"]
    assert not {
        "stable_share",
        "cvar20",
        "cvar20_flat",
        "run_sd",
        "best_minus_mean",
        "resource_consistency",
        "action_consistency",
        "icc",
        "effective_attempts",
    } & set(record)
    entry = record["pass"]["0.5"]
    assert not {"consistency", "mixed_share", "retry_gain", "luck"} & set(entry)
    assert {"pass_at_k", "pass_hat_k", "k"} <= set(entry)
    row = stats["pairs"][0]
    assert not {
        "p_wilcoxon",
        "mcnemar_a_only",
        "mcnemar_b_only",
        "p_mcnemar",
        "normalized_gain",
    } & set(row)
    assert {"p_sign", "wins", "losses", "mde", "ci_low", "ci_high", "p_holm"} <= set(
        row
    )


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


def test_incomplete_run_groups_never_substitute_for_missing_complete_groups():
    """Incomplete run groups never enter the compared set when none are complete."""
    cover = {
        "a": _covering(0, 99),
        "b": _covering(0, 98),
        "c": _covering(1, 99),
        **{k: _covering(0, 9) for k in ("d", "e", "f")},
    }
    assert compared_set(cover, []) == ([], [])
    assert compared_set(cover, ["a"]) == (["a"], sorted(cover["a"]))


def test_no_three_run_groups_on_two_shared_tasks_keeps_the_complete_set():
    """Two complete run groups stay the compared set while partials stay out."""
    cover = {"a": _covering(0, 2), "b": _covering(0, 2), "c": _covering(2, 2)}
    assert compared_set(cover, ["a", "b"]) == (["a", "b"], sorted(_covering(0, 2)))


def test_tied_incomplete_run_groups_stay_out_of_compared_set():
    """Tied partial coverages never replace an empty or small complete set."""
    cover = {k: _covering(0, 3) for k in ("a", "b", "c")} | {"d": _covering(0, 2)}
    assert compared_set(cover, []) == ([], [])
    assert compared_set(cover, ["a", "b"]) == (["a", "b"], sorted(_covering(0, 3)))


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


#: Eight tasks whose Holm family of six has one significant pair (c0 over c3), two
#: capped at p = 1, and c2 over c3, held back only by an earlier pair's adjusted p.
STEPPED = {
    "c0": [0.45, 0.54, 0.52, 0.66, 0.58, 0.53, 0.68, 0.55],
    "c1": [0.35, 0.70, 0.61, 0.48, 0.59, 0.69, 0.32, 0.50],
    "c2": [0.66, 0.35, 0.42, 0.33, 0.63, 0.43, 0.54, 0.48],
    "c3": [0.32, 0.24, 0.39, 0.16, 0.34, 0.41, 0.33, 0.45],
}


def _stepped():
    """The statistics of `STEPPED`, its pairs by group names, and its task means."""
    tasks = [f"t{i}" for i in range(8)]
    means = {c: dict(zip(tasks, v, strict=True)) for c, v in STEPPED.items()}
    values = [
        TrialValue(c, t, "reward", v, f"{c}-{t}")
        for c, by_task in means.items()
        for t, v in by_task.items()
    ]
    out = group_statistics(values, list(STEPPED), list(STEPPED))
    return out, {(p["a"], p["b"]): p for p in out["pairs"]}, means


def test_a_gap_interval_and_its_detectable_gap_agree_with_the_holm_verdict():
    """An interval excludes zero exactly when Holm p < 0.05, and no gap past its
    detectable gap is called not significant; the p values and tiers do not move."""
    out, rows, means = _stepped()
    assert len(rows) == 12
    for row in rows.values():
        holds = row["p_holm"] < 0.05
        assert (row["ci_low"] > 0 or row["ci_high"] < 0) == holds
        assert holds or abs(row["delta"]) <= row["mde"]
    plain = pair("c0", "c3", means)
    held = pair("c2", "c3", means)
    # Both plain intervals exclude zero, and c2 over c3 would pass at its own rank.
    assert plain["ci_low"] > 0 and held["ci_low"] > 0
    adjusted = [rows[k]["p_holm"] for k in (("c0", "c3"), ("c1", "c3"), ("c2", "c3"))]
    assert adjusted == pytest.approx([0.0140, 0.0525, 0.0525], abs=5e-5)
    assert held["p_t"] * 4 < 0.05 < rows["c2", "c3"]["p_holm"]
    assert rows["c0", "c1"]["p_holm"] == rows["c1", "c2"]["p_holm"] == 1.0
    assert out["tiers"] == {"c0": 1, "c1": 1, "c2": 1, "c3": 2}


def test_paired_gap_uses_student_t_at_the_level_holm_leaves_it():
    """The interval and the detectable gap take t at n - 1 degrees of freedom and at
    5% over the multiplier that made the pair's p its Holm p."""
    _, rows, means = _stepped()
    row, plain = rows["c0", "c3"], pair("c0", "c3", means)
    d = [a - b for a, b in zip(STEPPED["c0"], STEPPED["c3"], strict=True)]
    n, se = len(d), statistics.stdev(d) / math.sqrt(len(d))
    t = scipy_stats.t.ppf(1 - 0.025 / 6, n - 1)
    assert row["ci_low"] == pytest.approx(statistics.mean(d) - t * se)
    assert row["ci_high"] == pytest.approx(statistics.mean(d) + t * se)
    assert row["mde"] == pytest.approx((t + scipy_stats.t.ppf(0.8, n - 1)) * se)
    assert not {"detectable", "boot_low", "boot_high"} & set(row)
    # A pair tested alone, as the run comparison verdicts test it, keeps its 95%.
    t = scipy_stats.t.ppf(0.975, n - 1)
    assert plain["ci_low"] == pytest.approx(statistics.mean(d) - t * se)
    assert plain["mde"] == pytest.approx((t + scipy_stats.t.ppf(0.8, n - 1)) * se)


@pytest.mark.parametrize("family", [1, 120])
def test_a_holm_p_under_its_raw_p_never_narrows_the_interval(family):
    """A raw p taken back from a stored row can round above a Holm p of 0, or just above
    its own: both keep the plain 95% interval, where 0 divided by zero."""
    plain = pair(
        "a",
        "b",
        {"a": {"t0": 0.4, "t1": 0.9, "t2": 0.7}, "b": dict(t0=0.1, t1=0.2, t2=0.3)},
    )
    for raw, adjusted in ((1e-300, 0.0), (0.02, 0.019)):
        row = {**plain, "p_t": raw, "p_holm": adjusted}
        match_holm(row, family)
        for name in ("ci_low", "ci_high", "mde"):
            assert row[name] == pytest.approx(plain[name])


def test_a_task_every_configuration_scored_alike_stores_no_discrimination_quietly():
    """A constant task row stores no discrimination and raises no numpy warning."""
    rewards = {c: [v[0], v[1], 0.5, v[3], v[4]] for c, v in REWARDS.items()}
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        out = group_statistics(_values(rewards), list(rewards), list(rewards))
    flat = next(t for t in out["tasks"] if t["task"] == "t2")
    assert flat["discrimination"] is None and flat["spread"] == 0


def test_one_shared_task_stores_no_task_quality_instead_of_failing():
    """Three complete configurations on one task leave no task quality to store."""
    rewards = {c: [v[0]] for c, v in REWARDS.items()}
    values = [
        TrialValue(c, "t0", "reward", v[0], f"{c}-t0") for c, v in rewards.items()
    ]
    out = group_statistics(values, list(rewards), list(rewards))
    assert out["tasks"] == []


def test_a_compared_pair_is_tested_on_the_tasks_the_whole_compared_set_shares():
    """c0 and c1 also ran t4, which c2 did not: their Holm-adjusted row counts t0 to t3,
    as the omnibus does, while c3, outside the set, keeps every task it shares."""
    values = [v for v in _values() if not (v.config == "c2" and v.task == "t4")]
    stats = group_statistics(values, list(REWARDS), ["c0", "c1", "c2"])
    rows = {(r["a"], r["b"]): r for r in stats["pairs"]}
    assert stats["omnibus"]["tasks"] == 4
    assert rows[("c0", "c1")]["n"] == 4 and "p_holm" in rows[("c0", "c1")]
    assert rows[("c0", "c3")]["n"] == 5 and "p_holm" not in rows[("c0", "c3")]
    # Outside the family no p is adjusted, so the pair keeps its plain 95% interval.
    d = [a - b for a, b in zip(REWARDS["c0"], REWARDS["c3"], strict=True)]
    half = scipy_stats.t.ppf(0.975, 4) * statistics.stdev(d) / math.sqrt(5)
    assert rows[("c0", "c3")]["ci_low"] == pytest.approx(statistics.mean(d) - half)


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
    # Its zero-width t interval would exclude zero whatever the sign test says.
    assert flat["ci_low"] is flat["ci_high"] is flat["mde"] is None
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


def test_equal_differences_outside_the_compared_set_store_no_interval_either():
    """c4 skipped a task, so its pairs have no Holm p. It trails c0 by the same 0.2 on
    every task they share: no interval. Its other pairs keep their 95% interval."""
    tasks = [f"t{i}" for i in range(8)]
    scores = {**STEPPED, "c4": [v - 0.2 for v in STEPPED["c0"][:7]]}
    means = {c: dict(zip(tasks, v, strict=False)) for c, v in scores.items()}
    values = [
        TrialValue(c, t, "reward", v, f"{c}-{t}")
        for c, by_task in means.items()
        for t, v in by_task.items()
    ]
    out = group_statistics(values, list(scores), list(STEPPED))
    rows = {(p["a"], p["b"]): p for p in out["pairs"]}
    for flat in (rows["c0", "c4"], rows["c4", "c0"]):
        assert flat["p_t"] is None and "p_holm" not in flat
        assert flat["ci_low"] is flat["ci_high"] is flat["mde"] is None
    for other in ("c1", "c2", "c3"):
        assert rows[other, "c4"] == pair(other, "c4", means)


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


def test_a_median_measure_stores_no_interval_and_a_mean_keeps_its_t_interval():
    """A t interval describes a mean, so wall and agent time, medians since STA-1224,
    store none; cost keeps 10 plus or minus t(0.975, 3) * 2 / sqrt(4)."""
    keys = ("wall_seconds", "agent_execution_seconds", "cost_usd")
    rows = [{"key": key, "mean": 10.0, "sd": 2.0, "n": 4} for key in keys]
    _with_intervals(rows, MEDIAN_KEYS)
    found = {row["key"]: (row["ci_low"], row["ci_high"]) for row in rows}
    assert found["wall_seconds"] == found["agent_execution_seconds"] == (None, None)
    assert found["cost_usd"] == pytest.approx((6.8176, 13.1824), abs=1e-4)


def _attempts(scores):
    """Reward rows of `{config: {task: attempts}}`."""
    return [
        TrialValue(config, task, "reward", value, f"{config}-{task}-{n}")
        for config, tasks in scores.items()
        for task, attempts in tasks.items()
        for n, value in enumerate(attempts)
    ]


def test_a_task_mean_rounded_just_under_a_line_counts_at_it():
    """Five attempts that average 0.75 are stored as 0.7499999999999999 and reach the
    0.75 line (STA-1513); a task at 0.749 does not."""
    on_line = [0.35, 0.7, 0.9, 0.9, 0.9]
    assert float(np.mean(on_line)) == 0.7499999999999999
    rows = _attempts({"c0": {"o/on": on_line, "o/under": [0.749] * 5}})
    cover = group_statistics(rows, ["c0"], ["c0"])["config"]["c0"]["cover"]
    assert (cover["0.7"], cover["0.75"], cover["0.8"]) == (1.0, 0.5, 0.0)


@pytest.mark.parametrize("attempts", [1, 2])
def test_a_reward_rounded_just_under_a_pass_line_passes(attempts):
    """0.7 as 0.6999999999999998 (0.15, 0.95 and 1.0 averaged) passes at 0.7 in the pass
    rate, its interval and pass^k; 0.699 does not."""
    rows = _attempts(
        {"c0": {"o/on": [0.6999999999999998] * attempts, "o/under": [0.699] * attempts}}
    )
    entry = group_statistics(rows, ["c0"], ["c0"])["config"]["c0"]["pass"]["0.7"]
    assert entry["pass1"] == 0.5
    if attempts == 1:
        exact = scipy_stats.binomtest(1, 2).proportion_ci(method="exact")
        assert (entry["ci_low"], entry["ci_high"]) == (exact.low, exact.high)
    else:
        assert entry["pass_at_k"]["2"] == entry["pass_hat_k"]["2"] == 0.5


def test_a_tie_that_rounding_splits_is_no_win_and_ranks_as_a_tie():
    """c0 and c1 tie on t0, stored one rounding step apart: no win, no loss, and the
    same Friedman test as when both hold 0.8."""
    exact = {
        "c0": [0.8, 0.6, 0.5, 0.9, 0.3],
        "c1": [0.8, 0.5, 0.4, 0.7, 0.2],
        "c2": [0.3, 0.2, 0.1, 0.4, 0.15],
    }
    split = {**exact, "c1": [0.7999999999999999, *exact["c1"][1:]]}
    want, got = (group_statistics(_values(r), list(r), list(r)) for r in (exact, split))
    pairs = {(p["a"], p["b"]): p for p in got["pairs"]}
    assert (pairs["c0", "c1"]["wins"], pairs["c0", "c1"]["losses"]) == (4, 0)
    assert (pairs["c1", "c0"]["wins"], pairs["c1", "c0"]["losses"]) == (0, 4)
    for field in ("friedman_chi2", "friedman_p", "kendall_w"):
        assert got["omnibus"][field] == pytest.approx(want["omnibus"][field])


def test_a_real_small_difference_still_counts_as_a_win():
    """A millionth is far above rounding: one win, one loss and one tie."""
    ahead = {"t0": 0.500001, "t1": 0.4, "t2": 0.25}
    behind = {"t0": 0.5, "t1": 0.400001, "t2": 0.25}
    row = pair("a", "b", {"a": ahead, "b": behind})
    assert (row["wins"], row["losses"]) == (1, 1)


def test_run_groups_whose_means_differ_only_by_rounding_share_a_rank():
    """0.1, 0.2, 0.3 and 0.3, 0.2, 0.1 add to different floats: both groups are first,
    in the shown rank and in each resample that draws the three tasks alike."""
    scores = {
        "c0": [0.1, 0.2, 0.3, 0.0, 0.0],
        "c1": [0.3, 0.2, 0.1, 0.0, 0.0],
        "c2": [0.0, 0.0, 0.0, 0.0, 0.0],
    }
    ranks = group_statistics(_values(scores), list(scores), list(scores))["ranks"]
    assert [ranks[c]["point"] for c in scores] == [1, 1, 3]
    # c0 is first when it draws t2 at least as often as t0: over half by the tied draws.
    draws = np.random.default_rng(7).integers(0, 5, (200_000, 5))
    first = np.mean((draws == 2).sum(axis=1) >= (draws == 0).sum(axis=1))
    assert ranks["c0"]["p_first"] == pytest.approx(first, abs=0.03)


def test_a_rounding_step_between_tied_means_does_not_pick_the_tier_leader():
    """c0 and c1 both average 2.6 / 6, c1 a float step higher: c0, listed first, leads,
    and c2 is not told apart from it, though it is from c1."""
    scores = {
        "c0": [0.3, 0.5, 0.3, 0.4, 0.4, 0.7],
        "c1": [0.7, 0.2, 0.7, 0.2, 0.6, 0.2],
        "c2": [0.5, 0.0, 0.5, 0.0, 0.3, 0.0],
    }
    assert np.mean(scores["c1"]) > np.mean(scores["c0"])
    rows = _attempts(
        {c: {f"t{i}": [v] for i, v in enumerate(r)} for c, r in scores.items()}
    )
    out = group_statistics(rows, list(scores), list(scores))
    held = {(p["a"], p["b"]): p["p_holm"] < 0.05 for p in out["pairs"]}
    assert held["c1", "c2"] and not held["c0", "c2"]
    assert out["tiers"] == {"c0": 1, "c1": 1, "c2": 1}


def test_a_task_exactly_on_a_saturation_line_is_read_as_on_it():
    """Field means of 0.9 and 0.1 are saturated and a spread of exactly 0.05 is not,
    whichever side of the line the float falls."""
    four = {"high": [0.7, 0.95, 0.95, 1.0], "plain": [0.2, 0.5, 0.7, 0.6]}
    three = {
        "low": [0.0, 0.1, 0.2],
        "spread": [0.5, 0.55, 0.6],
        "plain": [0.2, 0.5, 0.7],
    }
    assert np.mean(four["high"]) < 0.9 and np.mean(three["low"]) > 0.1
    assert np.std(three["spread"], ddof=1) < 0.05
    found = {}
    for columns in (four, three):
        ids = [f"c{i}" for i in range(len(columns["plain"]))]
        rows = _attempts(
            {c: {t: [v[i]] for t, v in columns.items()} for i, c in enumerate(ids)}
        )
        for task in group_statistics(rows, ids, ids)["tasks"]:
            found[task["task"]] = task["saturated"]
    assert found == {"high": True, "low": True, "spread": False, "plain": False}


def test_equal_repeats_have_no_noise_to_divide_by():
    """Three attempts of 0.1 have a float spread of 1.7e-17, not zero; the task gets no
    signal-to-noise, where one with real noise keeps its ratio."""
    rows = _attempts(
        {
            c: {"same": [v] * 3, "noisy": [v - 0.05, v, v + 0.05]}
            for c, v in (("c0", 0.1), ("c1", 0.4), ("c2", 0.7))
        }
    )
    ids = ["c0", "c1", "c2"]
    tasks = {t["task"]: t["snr"] for t in group_statistics(rows, ids, ids)["tasks"]}
    assert tasks["same"] is None
    assert tasks["noisy"] == pytest.approx(0.3 / 0.05)


def test_graders_rank_two_cases_that_tie_but_for_rounding_as_a_tie():
    """Spearman and Kendall over cases read 0.7999999999999999 and 0.8 as one rank."""
    exact = [0.8, 0.8, 0.5, 0.3, 0.1]
    other = [0.9, 0.7, 0.6, 0.2, 0.3]
    split = [0.7999999999999999, *exact[1:]]
    values = [
        TrialValue("c0", f"case-{i}", grader, value, "")
        for grader, rewards in (("recall", split), ("review", other))
        for i, value in enumerate(rewards)
    ]
    [found] = judge_agreement(values)["pairs"]
    level = found["case_level"]
    assert level["kendall"] == pytest.approx(scipy_stats.kendalltau(exact, other)[0])
    assert level["spearman"] == pytest.approx(scipy_stats.spearmanr(exact, other)[0])
