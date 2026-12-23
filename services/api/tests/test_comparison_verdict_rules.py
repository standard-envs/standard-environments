"""The verdict rules over per-task means, with no database."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from statistics import stdev
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.analysis_targets import MeasuredVerdict
from ge_api.db.tables import ComparisonVerdict, RunGroup
from ge_api.schemas import ComparisonVerdictRead
from ge_api.services.analyze_statistics import gap_error, pair
from ge_api.services.comparison_verdict_reads import (
    _open_groups_statement,
    _paired,
    _read,
    _readable,
)
from ge_api.services.comparison_verdicts import _means, _scored, verdict_rows
from ge_api.services.metric_registry import VERDICT_MEASURES, VerdictMeasure
from ge_api.services.run_group_visibility import group_trial_data_readable_to
from ge_core.ports.identity import Principal, Role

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


def _shown(row: dict) -> ComparisonVerdictRead:
    """*row* as a reader gets it, once stored."""
    stored = ComparisonVerdict(
        **row, comparison_id=UUID(int=1), computed_at=datetime.now(UTC)
    )
    return _read(stored)


def _excludes_zero(row: ComparisonVerdictRead) -> bool:
    """Whether the interval a reader sees lies on one side of zero."""
    assert row.ci_low is not None and row.ci_high is not None
    return row.ci_low > 0 or row.ci_high < 0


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


def test_a_read_interval_excludes_zero_only_beside_a_called_verdict() -> None:
    """Three siblings' stored intervals exclude zero and one is called: a reader sees
    only that one off zero, and every other stored value unchanged."""
    arms = {
        BASE: _arm(0.3, 0.3, 0.3, 0.3, 0.3),
        EDIT: _arm(0.42, 0.4, 0.43, 0.41, 0.42),
        # Raw p 0.0127 times 4 is 0.0507; 0.0129 times 3 is 0.039, held back to 0.0507.
        THIRD: _arm(0.31, 0.36, 0.38, 0.38, 0.4),
        UUID(int=4): _arm(0.31, 0.33, 0.36, 0.36, 0.36),
        # Raw p 0.96 and 0.92, both capped at 1.
        UUID(int=5): _arm(0.2, 0.41, 0.31, 0.25, 0.34),
        UUID(int=6): _arm(0.41, 0.2, 0.25, 0.31, 0.35),
    }

    rows = _rows(arms)
    shown = [_shown(row) for row in rows]

    stored_apart = [row["ci_low"] > 0 or row["ci_high"] < 0 for row in rows]
    assert stored_apart == [True, True, True, False, False]
    held = pytest.approx(0.0507, abs=1e-4)
    assert [row["p_holm"] for row in rows[1:]] == [held, held, 1, 1]
    assert [_excludes_zero(row) for row in shown] == [True, *[False] * 4]
    assert [row.verdict for row in shown] == [
        MeasuredVerdict.IMPROVED,
        *[MeasuredVerdict.NO_CHANGE] * 4,
    ]
    kept = ("verdict", "tasks", "delta", "wins", "losses", "p_holm")
    for row, seen in zip(rows, shown, strict=True):
        assert [getattr(seen, name) for name in kept] == [row[name] for name in kept]
    for seen in shown[1:]:
        assert seen.delta is not None and seen.mde is not None
        assert abs(seen.delta) < seen.mde


def test_equal_differences_read_with_no_interval_or_detectable_gap() -> None:
    """The sign test judges them, so a zero-width interval off zero beside No detectable
    change is not shown; a sibling equal to the baseline keeps its zero interval."""
    base = _arm(0, 0, 0, 0, 0)
    ahead, same = map(_shown, _rows({BASE: base, EDIT: _arm(*[1] * 5), THIRD: base}))

    assert ahead.verdict is MeasuredVerdict.NO_CHANGE
    assert (ahead.delta, ahead.wins) == (1, 5)
    assert (ahead.ci_low, ahead.ci_high, ahead.mde) == (None, None, None)
    assert (same.ci_low, same.ci_high, same.mde) == (0, 0, 0)


@pytest.mark.parametrize(
    "edited", [(0.5, 0.9), tuple(0.9 + t / 1e6 for t in range(30))]
)
def test_a_stored_row_gives_back_its_standard_error_and_raw_p(edited) -> None:
    """At two shared tasks, the fewest a verdict takes, and at a gap far past its
    spread, a stored row gives back the numbers its verdict was judged on."""
    arm = {f"t{i}": value for i, value in enumerate(edited)}
    base = {task: i / 1e4 for i, task in enumerate(arm)}
    judged = pair(str(EDIT), str(BASE), {str(EDIT): arm, str(BASE): base})
    (row,) = _rows({BASE: base, EDIT: arm})
    stored = ComparisonVerdict(**row, comparison_id=UUID(int=1))
    gaps = [arm[task] - base[task] for task in arm]

    assert judged is not None and row["mde"] is not None
    assert gap_error(row["mde"], row["tasks"]) == pytest.approx(
        stdev(gaps) / math.sqrt(len(gaps)), rel=1e-9
    )
    assert _paired(stored)["p_t"] == pytest.approx(judged["p_t"], rel=1e-9, abs=0)


def test_a_lone_sibling_reads_its_plain_interval() -> None:
    """One sibling has nothing to adjust for, so its 95% interval stands."""
    (row,) = _rows(
        {BASE: _arm(0.1, 0.9, 0.3, 0.7, 0.5), EDIT: _arm(0.9, 0.1, 0.7, 0.3, 0.6)}
    )
    seen = _shown(row)

    for name in ("ci_low", "ci_high", "mde"):
        assert getattr(seen, name) == pytest.approx(row[name], rel=1e-9)


def test_a_zero_holm_p_reads_its_plain_interval() -> None:
    """A row stored with p_holm 0 whose raw p comes back as 1.2e-310: the read raised
    ZeroDivisionError. 1,100 equal gaps store 0 too and still show no interval."""
    row = {
        **_rows({BASE: _arm(0.5), EDIT: _arm(0.9)})[0],
        "verdict": MeasuredVerdict.IMPROVED,
        "tasks": 362,
        "delta": 0.4998932326034698,
        "ci_low": 0.49259103602645277,
        "ci_high": 0.5071954291804869,
        "mde": 0.010430995975864351,
        "wins": 362,
        "losses": 0,
        "p_holm": 0.0,
    }
    seen = _shown(row)
    tasks = [f"t{i}" for i in range(1100)]
    (equal,) = _rows({BASE: dict.fromkeys(tasks, 0.0), EDIT: dict.fromkeys(tasks, 1.0)})

    for name in ("ci_low", "ci_high", "mde"):
        assert getattr(seen, name) == pytest.approx(row[name], rel=1e-9)
    assert equal["p_holm"] == 0 and _shown(equal).ci_low is None


def test_a_too_few_row_reads_with_no_numbers() -> None:
    """A row with one shared task has nothing to restate."""
    (row,) = _rows({BASE: _arm(0.5), EDIT: _arm(0.9)})
    seen = _shown(row)

    assert seen.verdict is MeasuredVerdict.TOO_FEW
    assert (seen.delta, seen.ci_low, seen.mde) == (None, None, None)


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


def test_a_reward_rounded_just_under_the_pass_line_passes_as_on_the_board() -> None:
    """A stored 0.49999999999999994 is a pass at 0.5, and 0.499 is not (STA-1513)."""
    rewards = {"a/one": [0.49999999999999994, 0.499], "a/two": [0.5, 0.9]}
    means = _means({"reward": {BASE: rewards}})

    assert means["pass@0.5"] == {BASE: {"a/one": 0.5, "a/two": 1.0}}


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


def _verdict_rows(*groups: UUID) -> Any:
    """Verdict rows of one comparison, each naming a group and its baseline."""
    return [
        SimpleNamespace(
            comparison_id=UUID(int=1),
            measure="reward",
            group_id=group,
            baseline_group_id=BASE,
        )
        for group in groups
    ]


def _verdict_sql(statement: Any) -> str:
    """The statement as PostgreSQL gets it, with every value written in."""
    return str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


async def test_verdict_access_check_is_reused_and_equals_a_fresh_one() -> None:
    """Viewers of one kind run one statement, and each sends the SQL built for that
    viewer and those groups alone, whatever ran before it."""
    _open_groups_statement.cache_clear()
    viewers = [
        Principal(user_id=f"{role}-{name}", role=role)
        for role in Role
        for name in ("one", "two")
    ]
    sent: dict[bool, set[int]] = {True: set(), False: set()}
    for viewer in viewers:
        session = AsyncMock(scalars=AsyncMock(return_value=[]))
        assert await _readable(session, viewer, _verdict_rows(EDIT)) == set()

        sent_now = session.scalars.await_args_list[0].args
        assert len(sent_now) == 2, "the viewer and the groups are bound per call"
        statement, values = sent_now
        fresh = sa.select(RunGroup).where(
            RunGroup.group_id.in_(values["group_ids"]),
            group_trial_data_readable_to(viewer),
        )
        assert set(values["group_ids"]) == {BASE, EDIT}
        assert _verdict_sql(statement.params(values)) == _verdict_sql(fresh)
        sent[viewer.is_admin].add(id(statement))
    assert [len(ids) for ids in sent.values()] == [1, 1]


async def test_no_verdict_rows_ask_the_database_nothing() -> None:
    """With no row to check, the answer is the empty set and no access query runs."""
    session = AsyncMock()

    found = await _readable(
        cast(Any, session), Principal(user_id="viewer", role=Role.CONTRIBUTOR), []
    )

    assert found == set()
    session.scalars.assert_not_awaited()
