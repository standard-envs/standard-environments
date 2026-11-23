"""The verdict rules over per-task means, with no database."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.analysis_targets import MeasuredVerdict
from ge_api.services.analyze_statistics import pair
from ge_api.services.comparison_verdicts import _scored, verdict_rows
from ge_api.services.metric_registry import VERDICT_MEASURES, VerdictMeasure

BASE, EDIT, THIRD = uuid4(), uuid4(), uuid4()
REWARD = VerdictMeasure("reward", "Mean reward", "higher")
COST = VerdictMeasure("cost_usd", "Cost", "lower")
TASKS = ("a/one", "a/two", "a/three", "a/four", "a/five")


def _arm(*values: float) -> dict[str, float]:
    """Per-task means over `TASKS`, in order."""
    return dict(zip(TASKS, values, strict=False))


def _rows(arms: dict[UUID, dict[str, float]], measure: VerdictMeasure = REWARD):
    """The verdict rows of one measure over *arms*, the first arm the baseline."""
    return verdict_rows(list(arms), {measure.key: arms}, (measure,))


def test_a_pair_reports_its_wins_and_losses() -> None:
    """The win and loss counts are what the verdict line prints beside the interval."""
    row = pair("b", "a", {"a": _arm(0.1, 0.2, 0.3), "b": _arm(0.2, 0.1, 0.9)})

    assert row is not None
    assert (row["wins"], row["losses"]) == (2, 1)


def test_an_interval_above_zero_is_an_improvement() -> None:
    """The whole interval clearing zero is what earns the word Improved."""
    (row,) = _rows(
        {BASE: _arm(0.1, 0.2, 0.3, 0.2, 0.1), EDIT: _arm(0.6, 0.72, 0.81, 0.69, 0.64)}
    )

    assert row["verdict"] is MeasuredVerdict.IMPROVED
    assert row["group_id"] == EDIT and row["baseline_group_id"] == BASE
    assert row["tasks"] == 5 and row["wins"] == 5 and row["losses"] == 0
    assert row["ci_low"] > 0


def test_an_interval_below_zero_is_a_regression() -> None:
    """The mirror of an improvement, and the case that reopens an issue."""
    (row,) = _rows(
        {BASE: _arm(0.6, 0.72, 0.81, 0.69, 0.64), EDIT: _arm(0.1, 0.2, 0.3, 0.2, 0.1)}
    )

    assert row["verdict"] is MeasuredVerdict.REGRESSED
    assert row["ci_high"] < 0


def test_an_interval_crossing_zero_prints_the_smallest_detectable_gap() -> None:
    """A no-change verdict must say how small a gap this run could have seen."""
    (row,) = _rows(
        {BASE: _arm(0.1, 0.9, 0.3, 0.7, 0.5), EDIT: _arm(0.9, 0.1, 0.7, 0.3, 0.5)}
    )

    assert row["verdict"] is MeasuredVerdict.NO_CHANGE
    assert row["ci_low"] < 0 < row["ci_high"]
    assert row["mde"] > 0


def test_a_lower_is_better_measure_reads_a_drop_as_an_improvement() -> None:
    """Cost falls when it gets better, so the sign alone cannot decide a verdict."""
    (row,) = _rows(
        {BASE: _arm(2.0, 2.2, 2.1, 2.3, 2.4), EDIT: _arm(1.0, 1.3, 1.1, 1.2, 1.25)},
        COST,
    )

    assert row["verdict"] is MeasuredVerdict.IMPROVED
    assert row["delta"] < 0


@pytest.mark.parametrize(
    ("baseline", "edited"),
    [({}, {}), (_arm(0.5), _arm(0.9)), (_arm(0.1, 0.2), {"b/other": 0.9})],
)
def test_under_two_shared_tasks_says_too_few(baseline, edited) -> None:
    """One shared task or none has no spread, so the row carries no numbers."""
    (row,) = _rows({BASE: baseline, EDIT: edited})

    assert row["verdict"] is MeasuredVerdict.TOO_FEW
    assert row["delta"] is None and row["ci_low"] is None and row["mde"] is None


def test_a_flat_difference_has_a_zero_width_interval_and_a_sign_test() -> None:
    """Every task moving by the same 0.2 has zero spread (float noise included), so its
    p is the sign test's: 2 / 2**3 on three tasks, too few to decide."""
    (row,) = _rows({BASE: _arm(0.2, 0.3, 0.4), EDIT: _arm(0.4, 0.5, 0.6)})

    assert row["verdict"] is MeasuredVerdict.NO_CHANGE
    assert row["p_holm"] == pytest.approx(2 / 2**3)
    assert row["ci_low"] == pytest.approx(row["ci_high"])


def test_a_sibling_ahead_by_the_same_amount_everywhere_gets_a_verdict_row() -> None:
    """Five tasks all up by exactly 1.0 have no t p; the Holm family raised TypeError on
    it and failed the whole comparison, and now uses the sign test, 2 / 2**5."""
    (row,) = _rows({BASE: _arm(0, 0, 0, 0, 0), EDIT: _arm(1, 1, 1, 1, 1)})

    assert row["p_holm"] == pytest.approx(2 / 2**5)
    assert row["verdict"] is MeasuredVerdict.NO_CHANGE


def test_siblings_are_held_to_a_holm_adjustment_across_the_comparison() -> None:
    """A sibling that wins alone can lose its verdict once others share the test."""
    edit = _arm(0.4, 0.32, 0.36, 0.44, 0.34)
    third = _arm(0.4, 0.32, 0.36, 0.44, 0.33)
    base = _arm(0.3, 0.3, 0.3, 0.3, 0.3)
    alone = _rows({BASE: base, THIRD: third})[0]

    rows = {
        row["group_id"]: row for row in _rows({BASE: base, EDIT: edit, THIRD: third})
    }

    assert alone["verdict"] is MeasuredVerdict.IMPROVED
    assert rows[THIRD]["p_holm"] > alone["p_holm"]
    assert rows[THIRD]["verdict"] is MeasuredVerdict.NO_CHANGE


def test_every_sibling_gets_a_row_on_every_measure_in_measure_order() -> None:
    """A measure with no values still gets a row, so a missing cost reads too few."""
    arms = {BASE: _arm(0.1, 0.2), EDIT: _arm(0.2, 0.3), THIRD: _arm(0.3, 0.4)}

    rows = verdict_rows(list(arms), {"reward": arms}, (REWARD, COST))

    assert [(row["group_id"], row["measure"]) for row in rows] == [
        (EDIT, "reward"),
        (THIRD, "reward"),
        (EDIT, "cost_usd"),
        (THIRD, "cost_usd"),
    ]
    assert {row["verdict"] for row in rows[2:]} == {MeasuredVerdict.TOO_FEW}


def test_mean_reward_is_the_first_measure_and_pass_at_k_its_own_line() -> None:
    """Mean reward leads, since it alone moves an issue; pass@k never replaces it."""
    keys = [measure.key for measure in VERDICT_MEASURES]

    assert keys[:2] == ["reward", "pass@0.5"]
    assert "cost_usd" in keys


def test_a_comparisons_groups_bind_as_one_array_at_any_count() -> None:
    """`_scored` binds the comparison's groups as one array, so three groups render no
    more parameters than one."""

    def params(count: int) -> int:
        """The parameters `_scored` renders for *count* groups, expanded as sent."""
        compiled = _scored([uuid4() for _ in range(count)]).compile(
            dialect=postgresql.dialect(), compile_kwargs={"render_postcompile": True}
        )
        return len(compiled.params)

    # An expanding IN renders one parameter per group in each of its two reads.
    assert params(3) == params(1)
