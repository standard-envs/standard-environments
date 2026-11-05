"""The judging summary: judge pairs, a judge against itself, and Fleiss' kappa."""

from uuid import uuid4

import pytest
from scipy import stats as scipy_stats

from ge_api.schemas import JudgeSelectorsRead
from ge_api.services.analyze_judging import (
    NO_JUDGE,
    fleiss_kappa,
    judge_label,
    summarize,
)

HAIKU, LUNA, OPUS = "claude-code claude-haiku-5-5", "codex gpt-6-luna", "claude-code o"


def test_a_judge_is_named_by_its_jobs_selectors():
    """Backend, model and effort, as the job's launch snapshot names them."""
    assert judge_label(JudgeSelectorsRead(backend="codex", model="gpt-6-luna")) == LUNA
    assert judge_label(None) == NO_JUDGE


def test_two_judges_are_compared_on_the_runs_both_graded():
    """Shaped as the study board's haiku-counted, luna-additional runs (2026-11-04)."""
    runs = [uuid4() for _ in range(4)]
    haiku, luna = [0.9, 0.6, 0.3, 0.8], [0.8, 0.5, 0.4, 0.6]
    grades = [(r, HAIKU, h) for r, h in zip(runs, haiku, strict=True)]
    grades += [(r, LUNA, x) for r, x in zip(runs, luna, strict=True)]
    grades.append((uuid4(), HAIKU, 1.0))
    out = summarize(grades, {runs[0]: {"cA"}, runs[1]: {"cB"}})
    [pair] = out["pairs"]
    assert (pair["a"], pair["b"], pair["runs"]) == (HAIKU, LUNA, 4)
    assert pair["mean_diff"] == pytest.approx(-0.075)
    assert pair["mae"] == pytest.approx(0.125)
    assert pair["r"] == pytest.approx(scipy_stats.pearsonr(haiku, luna).statistic)
    assert out["groups"] == [{"config": "cA", "runs": 1}, {"config": "cB", "runs": 1}]
    assert [j["runs"] for j in out["judges"]] == [5, 4]


def test_a_judge_that_graded_a_run_again_is_measured_against_itself():
    """Pooled within-run SD and first-against-second grade over the repeated runs."""
    runs = [uuid4() for _ in range(3)]
    repeats = [[0.5, 0.7], [0.2, 0.2], [0.9, 0.6]]
    grades = [(r, LUNA, x) for r, g in zip(runs, repeats, strict=True) for x in g]
    [retest] = summarize(grades, {})["retest"]
    assert (retest["runs"], retest["grades"]) == (3, 6)
    assert retest["sd"] == pytest.approx(((0.02 + 0 + 0.045) / 3) ** 0.5)
    assert retest["same"] == pytest.approx(1 / 3)
    assert retest["r"] == pytest.approx(
        scipy_stats.pearsonr([0.5, 0.2, 0.9], [0.7, 0.2, 0.6]).statistic
    )


def test_the_pooled_sd_weighs_each_run_by_its_degrees_of_freedom():
    """A run graded five times weighs four times a run graded twice: squared deviations
    over every run, divided by the total degrees of freedom."""
    runs = [uuid4() for _ in range(2)]
    repeats = [[0.4, 0.6], [0.2, 0.2, 0.2, 0.2, 0.7]]
    grades = [(r, LUNA, x) for r, g in zip(runs, repeats, strict=True) for x in g]
    [retest] = summarize(grades, {})["retest"]
    squares = 0.02 + 4 * 0.1**2 + 0.4**2
    assert retest["sd"] == pytest.approx((squares / (1 + 4)) ** 0.5)


def test_a_run_two_groups_share_counts_in_each():
    """Two model groups of one model may hold one run: it counts once in each."""
    run = uuid4()
    out = summarize([(run, HAIKU, 0.5), (run, LUNA, 0.7)], {run: {"cA", "cB"}})
    assert out["groups"] == [{"config": "cA", "runs": 1}, {"config": "cB", "runs": 1}]


def test_fleiss_kappa_reads_pass_fail_agreement_beyond_chance():
    """Three judges who always agree read 1; split verdicts read below chance."""
    assert fleiss_kappa([[True] * 3, [False] * 3, [True] * 3, [False] * 3]) == 1
    split = [[True, True, False], [True, False, False]] * 2
    assert fleiss_kappa(split) == pytest.approx(-1 / 3)
    assert fleiss_kappa([[True] * 3] * 2) is None


def test_fleiss_kappa_needs_three_judges_on_a_run():
    """Runs two judges graded give pairs, not kappa."""
    run = uuid4()
    assert summarize([(run, HAIKU, 1.0), (run, LUNA, 0.0)], {})["fleiss"] is None
    three = summarize([(run, HAIKU, 1.0), (run, LUNA, 0.0), (run, OPUS, 1.0)], {})
    assert three["fleiss"] == {
        "runs": 1,
        "judges": 3,
        "kappa": pytest.approx(-0.5),
        "line": 0.5,
    }
