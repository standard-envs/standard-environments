"""The board's sector section: the gate, composition, strong and weak marks, ranks,
the sector-balanced score, and what a viewer who cannot see a task is shown."""

import json
import re
from itertools import combinations
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import numpy as np
import pytest
import sqlalchemy as sa
from scipy import stats as scipy_stats
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import CustomBenchmark
from ge_api.services import analyze_sectors
from ge_api.services.analyze_parts import _values
from ge_api.services.analyze_sectors import (
    THIN,
    board_sectors,
    labels_query,
)
from ge_api.services.analyze_stats import (
    _benchmark_listed_tasks,
    _dataset_listed_tasks,
    _trim_hidden_sectors,
)
from ge_core.ports.identity import Principal, Role
from ge_core.task_taxonomy import TAXONOMY_REGISTRY, TaxonomyAxis

DOMAINS = [t.key for t in TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.DOMAIN)]
CAPABILITIES = [t.key for t in TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.CAPABILITY)]


def _row(task, axis, term, primary=True):
    """One `LABELS` row, shaped as the query returns it."""
    return SimpleNamespace(task=task, axis=axis, term_key=term, is_primary=primary)


def _board(sizes, reward, configs=("cA", "cB")):
    """Tasks split across domains by *sizes*, each with a capability primary, and
    reward cells from ``reward(config, domain_index, j)`` for each of *configs*."""
    rows, cells, tasks = [], [], []
    for d, size in enumerate(sizes):
        for j in range(size):
            task = f"org/d{d}-t{j}"
            tasks.append(task)
            rows += [
                _row(task, "domain", DOMAINS[d]),
                _row(task, "capability", CAPABILITIES[j % 2]),
            ]
            for config in configs:
                cells.append(
                    {
                        "config": config,
                        "task": task,
                        "key": "reward",
                        "mean": reward(config, d, j),
                    }
                )
    return rows, cells, tasks


def test_a_board_with_too_few_labelled_tasks_shows_no_sectors_and_says_why():
    """Twenty tasks are under the 30-task gate: no axes, with the counts."""
    rows, cells, tasks = _board([10, 10], lambda c, d, j: 0.5)
    out = board_sectors(rows, cells, tasks, ["cA", "cB"], ["cA", "cB"], tasks)
    assert out["gate"]["ok"] is False and out["axes"] == []
    assert (out["gate"]["labelled"], out["gate"]["sectors"]) == (20, 2)


def test_each_task_counts_once_per_axis_and_unlabelled_and_thin_are_named():
    """A task's secondary moves no figure; a 3-task sector is thin; a task with no
    assignment is unlabelled."""
    rows, cells, tasks = _board([12, 12, 12, 3], lambda c, d, j: 0.5)
    rows.append(_row(tasks[0], "domain", DOMAINS[1], primary=False))
    tasks.append("org/no-labels")
    out = board_sectors(rows, cells, tasks, ["cA", "cB"], ["cA", "cB"], tasks)
    [domain] = [a for a in out["axes"] if a["axis"] == "domain"]
    by = {t["key"]: t for t in domain["terms"]}
    # The secondary on tasks[0] leaves DOMAINS[1] at 12 tasks, not 13.
    assert [by[k]["tasks"] for k in DOMAINS[:4]] == [12, 12, 12, 3]
    assert by[DOMAINS[3]]["thin"] is True
    assert (
        by[DOMAINS[0]]["label"]
        == TAXONOMY_REGISTRY.term(TaxonomyAxis.DOMAIN, DOMAINS[0]).label
    )
    assert domain["unlabelled"] == 1
    assert sum(t["tasks"] for t in domain["terms"]) + domain["unlabelled"] == len(tasks)


def test_a_planted_gap_is_marked_and_a_flat_group_is_not():
    """cA scores 0.9 in one sector and about 0.3 elsewhere; cB is flat: only cA's
    sector is marked, strong, after Benjamini-Hochberg over its sectors."""
    rng = np.random.default_rng(7)
    noise = rng.normal(0, 0.02, 200)

    def reward(config, d, j):
        """A planted strong sector for cA; cB the same everywhere."""
        base = 0.9 if (config == "cA" and d == 0) else 0.3
        return float(base + noise[d * 20 + j])

    rows, cells, tasks = _board([12, 12, 12, 12], reward)
    out = board_sectors(rows, cells, tasks, ["cA", "cB"], ["cA", "cB"], tasks)
    [domain] = [a for a in out["axes"] if a["axis"] == "domain"]
    marked = [(m["config"], m["term"], m["mark"]) for m in domain["marks"] if m["mark"]]
    assert ("cA", DOMAINS[0], "strong") in marked
    assert not [m for m in marked if m[0] == "cB"]
    assert {m["contrasts"] for m in domain["marks"] if m["config"] == "cA"} == {4}


def _marks(sizes, reward, configs, axis="domain"):
    """The marks of *axis* on `_board`'s board, by run group and term."""
    rows, cells, tasks = _board(sizes, reward, configs)
    out = board_sectors(rows, cells, tasks, configs, configs, tasks)
    [found] = [a for a in out["axes"] if a["axis"] == axis]
    return {(m["config"], m["term"]): m for m in found["marks"]}


def _exact(values, inside):
    """The two-sided shuffle p of the tasks at *inside*, over every equal choice."""
    n, total = len(inside), sum(values)

    def gap(chosen):
        """The mean of the *chosen* tasks less the mean of the others."""
        held = sum(values[i] for i in chosen)
        return held / n - (total - held) / (len(values) - n)

    real, gaps = gap(inside), [gap(c) for c in combinations(range(len(values)), n)]
    tails = sum(g <= real + 1e-9 for g in gaps), sum(g >= real - 1e-9 for g in gaps)
    return min(1.0, 2 * min(tails) / len(gaps))


def test_a_small_sector_that_scored_well_by_luck_is_not_marked():
    """Five of 60 tasks land in one sector and all score 1 where the rest split evenly:
    a resample of those five never scores low, but a shuffle often does as well."""
    marks = _marks([5, 20, 20, 15], lambda c, d, j: 1.0 if d == 0 else j % 2, ("cA",))
    lucky = marks["cA", DOMAINS[0]]
    assert lucky["diff"] == pytest.approx(1 - 27 / 55)
    assert 0.05 < lucky["p"] < 0.11
    assert not [m for m in marks.values() if m["mark"]]


@pytest.mark.parametrize(("others", "mark"), [((), "strong"), (tuple("BCDE"), None)])
def test_a_mark_is_corrected_over_every_run_group_on_the_axis(others, mark):
    """cA scores 10 of 12 in one sector and 14 of 36 elsewhere, p 0.017: real among its
    own four sectors, not among the twenty the table shows with four more groups."""
    ones = [10, 5, 5, 4]
    marks = _marks(
        [12, 12, 12, 12],
        lambda c, d, j: float(j < ones[d]) if c == "cA" else 0.5,
        ("cA", *(f"c{x}" for x in others)),
    )
    assert marks["cA", DOMAINS[0]]["p"] == pytest.approx(0.0173, abs=0.004)
    assert marks["cA", DOMAINS[0]]["mark"] == mark
    assert {m["contrasts"] for m in marks.values()} == {4}


def test_a_gap_no_shuffle_reaches_is_weak_at_the_smallest_p_twenty_thousand_give():
    """Twelve tasks at 0 beside 36 at 1: about one order in 70 billion is as far out."""
    marks = _marks([12, 12, 12, 12], lambda c, d, j: float(d > 0), ("cA",))
    found = marks["cA", DOMAINS[0]]
    assert (found["diff"], found["mark"]) == (-1.0, "weak")
    assert found["p"] == pytest.approx(2 / 20_001)


def test_a_sectors_p_is_the_exact_shuffle_p_over_the_tasks_the_group_ran():
    """cB ran 13 of the 40 tasks, some in two environments: every p is the one counted
    over all choices, and a sector with four of them inside or outside is not tested."""
    scores = [1, 1, 0.8, 0.6, 0.9, 0.2, 0, 0.4, 0.1, 0.3, 0.7, 0, 0.5]
    ran = [(0, j) for j in range(5)] + [(1, j) for j in range(4)]
    ran += [(2, j) for j in range(4)]
    rows, cells, tasks = _board([10, 10, 10, 10], lambda c, d, j: 0.5)
    environments = [
        t.key for t in TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.ENVIRONMENT)
    ][:3]
    held = {f"org/d{d}-t{j}": s for (d, j), s in zip(ran, scores, strict=True)}
    cells = [
        c | {"mean": held.get(c["task"], c["mean"])}
        for c in cells
        if c["config"] == "cA" or c["task"] in held
    ]
    carried = {t: {i % 3, (i // 2) % 3} for i, t in enumerate(tasks)}
    rows += [
        _row(task, "environment", environments[k], primary=False)
        for task, some in carried.items()
        for k in sorted(some)
    ]
    out = board_sectors(rows, cells, tasks, ["cA", "cB"], ["cA"], tasks)
    names, values = list(held), list(held.values())
    marks = {
        (a["axis"], m["term"]): m
        for a in out["axes"]
        for m in a["marks"]
        if m["config"] == "cB"
    }
    sectors = {("domain", DOMAINS[0]): list(range(5))} | {
        ("environment", environments[k]): [
            i for i, name in enumerate(names) if k in carried[name]
        ]
        for k in (0, 2)
    }
    assert sum(1 in carried[name] for name in names) == 9
    assert {k for k in marks if k[0] != "capability"} == set(sectors)
    for key, inside in sectors.items():
        assert marks[key]["p"] == pytest.approx(_exact(values, inside), abs=0.015), key


def test_two_builds_of_one_board_agree_on_every_mark():
    """The same figures in another row order give the same p and q to the last digit."""
    rng = np.random.default_rng(3)
    scores = rng.random((3, 4, 12))
    rows, cells, tasks = _board(
        [12, 12, 12, 12],
        lambda c, d, j: float(scores["ABC".index(c[1]), d, j]),
        ("cA", "cB", "cC"),
    )
    ids = ["cA", "cB", "cC"]
    first = board_sectors(rows, cells, tasks, ids, ids, tasks)
    again = board_sectors(rows[::-1], cells[::-1], tasks, ids, ids, tasks)
    assert [a["marks"] for a in first["axes"]] == [a["marks"] for a in again["axes"]]
    assert len({m["p"] for m in first["axes"][0]["marks"]}) > 6


def test_a_sector_whose_winner_is_not_the_overall_winner_is_a_reversal():
    """cA leads overall; cB leads one sector; tau of that sector's order is -1."""

    def reward(config, d, j):
        """cA ahead in three sectors, cB ahead in the first."""
        return (
            (0.8 if config == "cB" else 0.4)
            if d == 0
            else (0.9 if config == "cA" else 0.5)
        )

    rows, cells, tasks = _board([10, 10, 10, 10], reward)
    out = board_sectors(rows, cells, tasks, ["cA", "cB"], ["cA", "cB"], tasks)
    [domain] = [a for a in out["axes"] if a["axis"] == "domain"]
    ranks = {r["term"]: r for r in domain["ranks"]}
    assert domain["overall_order"] == ["cA", "cB"]
    assert (
        ranks[DOMAINS[0]]["reversal"] is True and ranks[DOMAINS[1]]["reversal"] is False
    )
    assert ranks[DOMAINS[0]]["tau"] == pytest.approx(
        scipy_stats.kendalltau([0, 1], [1, 0]).statistic
    )


def _first_rank(sizes, reward, configs=("cA", "cB")):
    """The first domain's rank row on a board of *configs*, cA leading overall."""
    rows, cells, tasks = _board(sizes, reward, configs)
    out = board_sectors(rows, cells, tasks, configs, configs, tasks)
    [domain] = [a for a in out["axes"] if a["axis"] == "domain"]
    assert domain["overall_order"][0] == "cA"
    [row] = [r for r in domain["ranks"] if r["term"] == DOMAINS[0]]
    return row


def test_a_sector_led_by_noise_names_its_leader_and_is_no_reversal():
    """cB wins six of the first sector's ten tasks and cA the other four: cB has the top
    mean there, by no more than chance."""

    def reward(config, d, j):
        """One winner per task in the first sector; cA ahead in the other three."""
        if d == 0:
            return float((config == "cB") == (j < 6))
        return 0.9 if config == "cA" else 0.5

    row = _first_rank([10, 10, 10, 10], reward)
    assert row["order"] == ["cB", "cA"]
    assert row["leaders"] == ["cB"]
    assert row["reversal"] is False


@pytest.mark.parametrize(("odd", "holds"), [(-0.6, True), (-0.45, False)])
def test_a_lead_is_corrected_for_the_other_leads_tested_on_its_axis(odd, holds):
    """cB's lead in the first domain has p 0.07: it holds as its axis's one test, though
    a capability is tested too, and not beside two more domains cB leads by noise."""
    lead = [0.4] * 7 + [-0.25] * 3

    def reward(config, d, j):
        """cB's gap over cA, split evenly about 0.5: cB leads the even tasks by noise,
        cA the odd ones, and *odd* sets who leads the second and third domains."""
        gap = lead[j]
        if d and j % 2:
            gap = odd if d < 3 else -0.6
        elif d:
            gap = 0.5 if d < 3 else -0.5
        return 0.5 + (gap if config == "cB" else -gap) / 2

    row = _first_rank([10] * 5, reward)
    assert row["leaders"] == ["cB"]
    assert row["reversal"] is holds


@pytest.mark.parametrize(("lucky", "holds"), [(True, False), (False, True)])
def test_groups_tied_for_a_sectors_lead_must_each_be_really_ahead(lucky, holds):
    """cB and cC tie for the first sector's lead: cC's, when it comes from two tasks
    alone, is chance, so the sector has no different leader."""

    def reward(config, d, j):
        """cB steadily ahead of cA in the first sector, cC level with cB on the mean."""
        if d:
            return 0.9 if config == "cA" else 0.3
        if config == "cC" and lucky:
            return 1.0 if j < 2 else 0.5
        return 0.5 if config == "cA" else 0.6

    row = _first_rank([10, 10, 10, 10], reward, ("cA", "cB", "cC"))
    assert row["leaders"] == ["cB", "cC"]
    assert row["reversal"] is holds


@pytest.mark.parametrize(("swings", "holds"), [(True, False), (False, True)])
def test_every_group_tied_for_the_overall_lead_must_be_really_beaten(swings, holds):
    """cA and cC tie overall: cB beats cA steadily in the first sector, and cC only by
    chance when cC wins half of its tasks outright."""

    def reward(config, d, j):
        """cB ahead in the first sector only; cC has cA's mean there and elsewhere."""
        if d:
            return 0.25 if config == "cB" else 1.0
        if config == "cC" and swings:
            return float(j % 2)
        return 0.65 if config == "cB" else 0.5

    row = _first_rank([10, 10, 10, 10], reward, ("cA", "cB", "cC"))
    assert row["leaders"] == ["cB"]
    assert row["reversal"] is holds


def test_a_sector_where_the_groups_tie_is_no_reversal_and_has_no_tau():
    """cB leads overall and ties cA in one sector (16 of 84 sector rows on the
    2026-11-04 production copy tie): the tie is no reversal, and tau is undefined."""

    def reward(config, d, j):
        """Both 0.6 in the first sector, cB ahead in the other three."""
        return 0.6 if d == 0 else (0.9 if config == "cB" else 0.5)

    rows, cells, tasks = _board([10, 10, 10, 10], reward)
    out = board_sectors(rows, cells, tasks, ["cA", "cB"], ["cA", "cB"], tasks)
    [domain] = [a for a in out["axes"] if a["axis"] == "domain"]
    ranks = {r["term"]: r for r in domain["ranks"]}
    assert domain["overall_order"] == ["cB", "cA"]
    assert ranks[DOMAINS[0]]["reversal"] is False
    assert ranks[DOMAINS[0]]["tau"] is None
    assert ranks[DOMAINS[1]]["tau"] == pytest.approx(1.0)


def test_a_sector_tie_that_rounding_splits_counts_as_a_tie_in_tau():
    """cA and cB score 0.1, 0.2 and 0.3 in another order in one sector, so their means
    differ by rounding alone: tau reads the tie, as on equal means (STA-1513)."""
    steps = {"cA": [0.1, 0.2, 0.3, 0.0, 0.0], "cB": [0.3, 0.2, 0.1, 0.0, 0.0]}
    assert float(np.mean(steps["cA"])) != float(np.mean(steps["cB"]))
    level = {"cA": 0.9, "cB": 0.7, "cC": 0.5}

    def reward(config, d, j):
        """cA and cB tied over cC in the first sector, cA, cB, cC in the others."""
        return steps.get(config, [0.0] * 5)[j] if d == 0 else level[config]

    ids = ["cA", "cB", "cC"]
    rows, cells, tasks = _board([5, 10, 10, 10], reward, ids)
    out = board_sectors(rows, cells, tasks, ids, ids, tasks)
    [domain] = [a for a in out["axes"] if a["axis"] == "domain"]
    [first] = [r for r in domain["ranks"] if r["term"] == DOMAINS[0]]
    tied = scipy_stats.kendalltau([3, 2, 1], [2, 2, 1]).statistic
    assert first["tau"] == pytest.approx(tied)


def test_a_task_counted_in_a_term_is_not_also_a_secondary_of_it():
    """The environment axis has no primary (17,574 catalog tasks, 2026-11-04), so each
    task counts in every term it carries and none of them is a secondary."""
    rows, cells, tasks = _board([10, 10, 10, 10], lambda c, d, j: 0.5)
    environments = [
        t.key for t in TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.ENVIRONMENT)
    ]
    rows += [
        _row(task, "environment", term, primary=False)
        for task in tasks
        for term in environments[:2]
    ]
    out = board_sectors(rows, cells, tasks, ["cA", "cB"], ["cA", "cB"], tasks)
    [env] = [a for a in out["axes"] if a["axis"] == "environment"]
    assert env["primaries"] is False
    assert [t["tasks"] for t in env["terms"]] == [40, 40]


def test_a_term_names_its_tasks_and_no_label_confidence_or_secondary_count():
    """A term carries its key, label, task count, thin flag and task keys only, with
    no unsure-label or secondary count."""
    rows, cells, tasks = _board([12, 12, 12, 3], lambda c, d, j: 0.5)
    rows.append(_row(tasks[0], "domain", DOMAINS[1], primary=False))
    out = board_sectors(rows, cells, tasks, ["cA", "cB"], ["cA", "cB"], tasks)
    terms = [term for axis in out["axes"] for term in axis["terms"]]
    assert terms
    assert all(set(t) == {"key", "label", "tasks", "thin", "task_keys"} for t in terms)


def test_the_overall_order_is_taken_over_the_tasks_every_compared_group_ran():
    """cA leads cB on every shared task; 20 easy tasks only cB ran (an incomplete row
    `compared_set` admits) leave the overall order alone, so no sector reverses it."""
    rows, cells, tasks = _board(
        [10, 10, 10, 10], lambda c, d, j: 0.7 if c == "cA" else 0.6
    )
    shared = list(tasks)
    for j in range(20):
        task = f"org/extra-t{j}"
        tasks.append(task)
        rows += [
            _row(task, "domain", DOMAINS[4]),
            _row(task, "capability", CAPABILITIES[0]),
        ]
        cells.append({"config": "cB", "task": task, "key": "reward", "mean": 1.0})
    out = board_sectors(rows, cells, tasks, ["cA", "cB"], ["cA", "cB"], shared)
    [domain] = [a for a in out["axes"] if a["axis"] == "domain"]
    assert domain["overall_order"] == ["cA", "cB"]
    assert domain["ranks"] and not any(r["reversal"] for r in domain["ranks"])


def test_the_sector_balanced_score_weighs_each_sector_once():
    """A large sector cA does well in lifts its task-weighted score above its
    sector-balanced one."""
    rows, cells, tasks = _board([40, 5, 5], lambda c, d, j: 0.9 if d == 0 else 0.1)
    out = board_sectors(rows, cells, tasks, ["cA", "cB"], ["cA", "cB"], tasks)
    [domain] = [a for a in out["axes"] if a["axis"] == "domain"]
    [a] = [b for b in domain["balanced"] if b["config"] == "cA"]
    assert a["micro"] == pytest.approx((40 * 0.9 + 10 * 0.1) / 50)
    assert a["macro"] == pytest.approx((0.9 + 0.1 + 0.1) / 3)


def test_a_sectors_interval_does_not_move_when_another_sector_changes():
    """Each sector's interval reads its own tasks, so a task elsewhere leaves it."""
    rows, cells, tasks = _board([12, 12, 12], lambda c, d, j: 0.1 * (j % 7))
    first = board_sectors(rows, cells, tasks, ["cA", "cB"], ["cA", "cB"], tasks)
    rows2, cells2, tasks2 = _board([12, 12, 13], lambda c, d, j: 0.1 * (j % 7))
    second = board_sectors(rows2, cells2, tasks2, ["cA", "cB"], ["cA", "cB"], tasks2)

    def interval(out):
        """cA's reward interval in the first domain."""
        [domain] = [a for a in out["axes"] if a["axis"] == "domain"]
        [cell] = [
            c
            for c in domain["cells"]
            if c["config"] == "cA" and c["term"] == DOMAINS[0] and c["key"] == "reward"
        ]
        return cell["lo"], cell["hi"]

    assert interval(first) == interval(second)


def test_a_sectors_interval_is_the_t_interval_from_five_tasks_up():
    """Five tasks give the Student t interval of their mean; four give none."""
    rows, cells, tasks = _board([5, 12, 12, 4], lambda c, d, j: 0.2 * (j % 4))
    out = board_sectors(rows, cells, tasks, ["cA"], ["cA"], tasks)
    [domain] = [a for a in out["axes"] if a["axis"] == "domain"]
    by = {c["term"]: c for c in domain["cells"]}
    five = [0.0, 0.2, 0.4, 0.6, 0.0]
    t = scipy_stats.t.interval(0.95, 4, np.mean(five), scipy_stats.sem(five))
    assert (by[DOMAINS[0]]["lo"], by[DOMAINS[0]]["hi"]) == pytest.approx(t)
    assert (by[DOMAINS[3]]["lo"], by[DOMAINS[3]]["hi"]) == (None, None)


def test_a_thin_sector_holding_a_hidden_task_shows_no_figure():
    """A sector of fewer than three tasks reveals a hidden task's score; it keeps its
    count and loses its figures for that viewer (sector plan Q5)."""
    rows, cells, tasks = _board([12, 12, 12, 2], lambda c, d, j: 0.5)
    board = {
        "sectors": board_sectors(rows, cells, tasks, ["cA", "cB"], ["cA", "cB"], tasks)
    }
    _trim_hidden_sectors(board, {"org/d3-t0"})
    [domain] = [a for a in board["sectors"]["axes"] if a["axis"] == "domain"]
    assert not [c for c in domain["cells"] if c["term"] == DOMAINS[3]]
    assert [c for c in domain["cells"] if c["term"] == DOMAINS[0]]
    assert {t["key"]: t["tasks"] for t in domain["terms"]}[DOMAINS[3]] == 2


def test_a_board_stored_with_the_old_label_counts_is_trimmed_as_a_rebuilt_one():
    """A stored board whose terms carry `low_confidence` and `also` is trimmed as a
    rebuilt one: the hidden-task trim reads neither and serves them as stored."""
    rows, cells, tasks = _board([12, 12, 12, 2], lambda c, d, j: 0.5)
    board = {
        "sectors": board_sectors(rows, cells, tasks, ["cA", "cB"], ["cA", "cB"], tasks)
    }
    for axis in board["sectors"]["axes"]:
        for term in axis["terms"]:
            term.update(low_confidence=0, also=0)
    _trim_hidden_sectors(board, {"org/d3-t0"})
    [domain] = [a for a in board["sectors"]["axes"] if a["axis"] == "domain"]
    assert not [c for c in domain["cells"] if c["term"] == DOMAINS[3]]
    assert [c for c in domain["cells"] if c["term"] == DOMAINS[0]]
    assert all({"low_confidence", "also"} <= set(t) for t in domain["terms"])


def test_a_pair_cell_counts_the_pair_tasks_its_run_group_has_a_reward_for():
    """cB has no reward on two of a pair's six tasks: its cell averages the other four
    and says so, while cA's covers all six."""
    rows, cells, tasks = _board([12, 12, 12], lambda c, d, j: 0.1 * j)
    cells = [
        c
        for c in cells
        if not (c["config"] == "cB" and c["task"] in {"org/d0-t0", "org/d0-t2"})
    ]
    out = board_sectors(rows, cells, tasks, ["cA", "cB"], ["cA", "cB"], tasks)
    [pair] = [
        p
        for p in out["cross"]
        if (p["domain"], p["capability"]) == (DOMAINS[0], CAPABILITIES[0])
    ]
    by = {c["config"]: c for c in pair["cells"]}
    assert pair["tasks"] == 6
    assert (by["cA"]["n_tasks"], by["cB"]["n_tasks"]) == (6, 4)
    assert by["cB"]["mean"] == pytest.approx(np.mean([0.4, 0.6, 0.8, 1.0]))


def test_pairs_of_equal_size_keep_one_order_whatever_the_task_order():
    """Six pairs of six tasks each come out largest first, ties by domain and then
    capability key, whether the tasks are read forwards or backwards."""
    rows, cells, tasks = _board([12, 12, 12], lambda c, d, j: 0.5)

    def order(task_order):
        """The pairs' keys in the order the section lists them."""
        out = board_sectors(rows, cells, task_order, ["cA", "cB"], ["cA", "cB"], tasks)
        return [(p["domain"], p["capability"]) for p in out["cross"]]

    assert order(tasks) == order(tasks[::-1]) == sorted(order(tasks))
    assert len(order(tasks)) == 6


def test_a_sector_cell_stores_the_registrys_aggregate_beside_the_mean():
    """Times and output tokens store the median, so one runaway task moves no bar; cost
    and the agent failure rate, which no registry row makes a median, store the mean."""
    rows, cells, tasks = _board([12, 12, 12], lambda c, d, j: 0.5)
    medians = ("wall_seconds", "agent_execution_seconds", "output_tokens")
    keys = (*medians, "cost_usd", "agent_failure")
    # RandomBench's shape (2026-12-22): most tasks take minutes and one takes 20 hours.
    cells += [
        {
            "config": "cA",
            "task": f"org/d0-t{j}",
            "key": key,
            "mean": 72_000.0 if j == 11 else 100.0 + j,
        }
        for key in keys
        for j in range(12)
    ]
    out = board_sectors(rows, cells, tasks, ["cA", "cB"], ["cA", "cB"], tasks)
    axis = next(a for a in out["axes"] if a["axis"] == "domain")
    found = {
        c["key"]: c
        for c in axis["cells"]
        if (c["config"], c["term"]) == ("cA", DOMAINS[0])
    }
    mean = pytest.approx(6096.25)
    assert {k: found[k]["mean"] for k in keys} == dict.fromkeys(keys, mean)
    assert {k: found[k]["value"] for k in medians} == dict.fromkeys(medians, 105.5)
    assert found["cost_usd"]["value"] == found["agent_failure"]["value"] == mean
    assert found["reward"]["value"] == 0.5


def test_the_sector_module_names_no_registry_term():
    """Sector names come from registry rows, never from the module's own text."""
    source = Path(analyze_sectors.__file__).read_text()
    keys = {
        t.key
        for axis in TAXONOMY_REGISTRY.axes
        for t in TAXONOMY_REGISTRY.terms_for(axis)
    }
    assert not [k for k in keys if re.search(rf"\b{re.escape(k)}\b", source)]
    assert THIN == 5


def _compile_pg(stmt: sa.Executable) -> tuple[str, dict[str, object]]:
    """Compile *stmt* for Postgres and return its SQL text and bound params."""
    compiled = stmt.compile(dialect=postgresql.dialect())
    return str(compiled), dict(compiled.params)


def test_labels_query_uses_listed_cte_and_visibility_predicates():
    """`labels_query` joins newest visible listed versions over ran versions via
    `coalesce(listed.task_id, ran.task_id)` and enforces viewer visibility."""
    assert not hasattr(analyze_sectors, "select_label_task_ids")
    trial_id = uuid4()
    owner = Principal(user_id="owner-1", role=Role.CONTRIBUTOR)
    public_bm = CustomBenchmark(
        benchmark_id=uuid4(),
        owner_id="owner-1",
        name="RandomBench",
        visibility="public",
        archived_at=None,
        deletion_started_at=None,
    )
    private_bm = CustomBenchmark(
        benchmark_id=uuid4(),
        owner_id="owner-1",
        name="PrivateBench",
        visibility="private",
        archived_at=None,
        deletion_started_at=None,
    )
    dataset_id = uuid4()

    public_bm_sql, public_bm_params = _compile_pg(
        labels_query(
            [trial_id],
            TAXONOMY_REGISTRY.version,
            listed=_benchmark_listed_tasks(public_bm, owner),
        )
    )
    assert (
        "SELECT DISTINCT ON (trial_outcomes.task_org, trial_outcomes.task_name)"
        in public_bm_sql
    )
    assert (
        "ORDER BY trial_outcomes.task_org, trial_outcomes.task_name, "
        "tasks.version DESC, tasks.task_id DESC" in public_bm_sql
    )
    assert "SELECT DISTINCT ON (tasks.org, tasks.name)" in public_bm_sql
    assert (
        "ORDER BY tasks.org, tasks.name, tasks.version DESC, tasks.task_id DESC"
        in public_bm_sql
    )
    assert (
        "custom_benchmark_tasks.task_id = tasks.task_id "
        "AND custom_benchmark_tasks.task_digest = tasks.digest" in public_bm_sql
    )
    assert (
        "FROM ran LEFT OUTER JOIN listed "
        "ON listed.org = ran.org AND listed.name = ran.name" in public_bm_sql
    )
    assert "coalesce(listed.task_id, ran.task_id) AS task_id" in public_bm_sql
    assert (
        "task_taxonomy_assignments.task_id = chosen.task_id "
        "AND task_taxonomy_assignments.taxonomy_version =" in public_bm_sql
    )
    assert public_bm.benchmark_id in public_bm_params.values()
    assert [trial_id] in public_bm_params.values()
    assert "tasks.contributor_id" not in public_bm_sql

    private_bm_sql, private_bm_params = _compile_pg(
        labels_query(
            [trial_id],
            TAXONOMY_REGISTRY.version,
            listed=_benchmark_listed_tasks(private_bm, owner),
        )
    )
    assert "custom_benchmark_tasks" in private_bm_sql
    assert "tasks.contributor_id =" in private_bm_sql
    assert owner.user_id in private_bm_params.values()

    public_ds_sql, public_ds_params = _compile_pg(
        labels_query(
            [trial_id],
            TAXONOMY_REGISTRY.version,
            listed=_dataset_listed_tasks(dataset_id, None),
        )
    )
    assert "canonical_dataset_tasks.task_id = tasks.task_id" in public_ds_sql
    assert dataset_id in public_ds_params.values()
    assert "coalesce(listed.task_id, ran.task_id) AS task_id" in public_ds_sql
    assert "tasks.contributor_id" not in public_ds_sql

    custom_ds_sql, custom_ds_params = _compile_pg(
        labels_query(
            [trial_id],
            TAXONOMY_REGISTRY.version,
            listed=_dataset_listed_tasks(dataset_id, owner),
        )
    )
    assert "canonical_dataset_tasks.task_id = tasks.task_id" in custom_ds_sql
    assert "tasks.contributor_id =" in custom_ds_sql
    assert owner.user_id in custom_ds_params.values()

    fallback_sql, fallback_params = _compile_pg(
        labels_query([], TAXONOMY_REGISTRY.version, listed=None)
    )
    assert "WITH ran AS" in fallback_sql
    assert "listed AS" not in fallback_sql
    assert [] in fallback_params.values()


#: The page's fixture for the sector figures it works out from the task values.
FOLDS = (
    Path(__file__).parents[3]
    / "web/src/components/analyze-board/fixtures/sector-folds.json"
)


def _folds(monkeypatch):
    """A board's sectors and task values as they are stored, and `folded`: the cells the
    build would write for a mean and a median measure it stores none for."""
    folded = ("turns", "ttft_p50_ms")
    configs = ["c0", "c1", "c2"]
    rows, cells, tasks = _board([12, 12, 10, 2], lambda c, d, j: 0.5, configs)
    for i, cell in enumerate(list(cells)):
        group, at = configs.index(cell["config"]), tasks.index(cell["task"])
        cell |= {"mean": (at * 7 + group * 3) % 10 / 10, "n": 1}
        # c1 skips turns on every fifth task, and c2 has them on every third alone.
        skips = at % 5 == 0 if group == 1 else group == 2 and at % 3 > 0
        figures = {
            "wall_seconds": 60.0 + i * i % 97,
            "ttft_p50_ms": 300.0 + i * 37 % 211,
        }
        figures |= {} if skips else {"turns": 5.0 + i * 11 % 23}
        cells += [cell | {"key": key, "mean": mean} for key, mean in figures.items()]
    args = (rows, cells, tasks, configs, configs, tasks)
    sectors = board_sectors(*args)
    monkeypatch.setattr(analyze_sectors, "KEYS", analyze_sectors.KEYS + folded)
    return {
        "sectors": sectors,
        "task_values": {k: part.content for k, part in _values(cells).items()},
        "folded": {
            axis["axis"]: [c for c in axis["cells"] if c["key"] in folded]
            for axis in board_sectors(*args)["axes"]
        },
    }


def test_the_web_fold_fixture_is_what_the_build_writes(monkeypatch):
    """The page's tests hold its own sector figures to `folded`, so the build must
    write this file, to nine places: a sum's last bit differs between machines."""

    def rounded(text):
        """*text*'s document with every float at nine places."""
        return json.loads(text, parse_float=lambda n: round(float(n), 9))

    assert rounded(json.dumps(_folds(monkeypatch))) == rounded(FOLDS.read_text())
