"""`group_statistics` returns what it returned before PR 13 rewrote its hot spots, on
eleven seeded fixtures; run this file as a script to record the values again."""

import hashlib
import json
import math
from pathlib import Path
from typing import Any

import pytest
from analyze_statistics_support import FIXTURES

from ge_api.services.analyze_statistics import group_statistics

GOLDEN = Path(__file__).parent / "fixtures" / "analyze_statistics_golden.json"
#: Floats compare to this many significant digits: Mac and Linux BLAS (`corrcoef`) and
#: the Rasch fit differ in the later ones; the timing script's byte compare is exact.
DIGITS = 9
#: Fields compared with every digit: the marks and the chance count of duplicate tasks.
EXACT = ("task_corr_marks",)


def _rounded(value: Any) -> Any:
    """*value* with every float cut to DIGITS significant digits."""
    if isinstance(value, dict):
        return {k: _rounded(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_rounded(v) for v in value]
    if isinstance(value, float):
        return float(f"{value:.{DIGITS}g}")
    return value


def digests(out: dict[str, Any]) -> dict[str, str]:
    """Per top-level field, the sha256 of its JSON with sorted keys."""
    return {
        field: hashlib.sha256(
            json.dumps(
                value if field in EXACT else _rounded(value),
                sort_keys=True,
                allow_nan=False,
            ).encode()
        ).hexdigest()
        for field, value in out.items()
    }


def _assert_plain(value: Any, path: str = "out") -> None:
    """Fail on anything JSON would store differently: a numpy scalar, NaN or infinity,
    a non-string key, or any other type."""
    if isinstance(value, dict):
        for key, item in value.items():
            assert type(key) is str, f"{path}: key {key!r}"
            _assert_plain(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _assert_plain(item, f"{path}[{index}]")
    elif type(value) is float:
        assert math.isfinite(value), f"{path}: {value}"
    else:
        assert type(value) in (str, int, bool, type(None)), f"{path}: {type(value)}"


@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_every_statistic_equals_the_one_recorded_before_the_rewrite(name):
    """Each field's digest equals the one recorded from the code before PR 13: ints,
    strings, bools, marks and chance exactly, other floats to nine digits."""
    recorded = json.loads(GOLDEN.read_text())["fixtures"][name]
    assert digests(group_statistics(*FIXTURES[name]())) == recorded


@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_no_numpy_type_or_non_finite_number_reaches_the_document(name):
    """The stored document holds only str, int, bool, finite float and None, in dicts
    and lists, whichever fixture it comes from."""
    _assert_plain(group_statistics(*FIXTURES[name]()))


def test_a_constant_task_has_no_correlation_and_a_one_group_task_is_left_out():
    """A task every group scored 0.6 stores no discrimination and no correlation; a task
    only one group ran is not in the compared tasks."""
    out = group_statistics(*FIXTURES["edges"]())
    rows = {row["task"]: row for row in out["tasks"]}
    assert rows["org/t000"]["discrimination"] is None
    assert all(
        p["r"] is None for p in out["task_corr"] if "org/t000" in (p["a"], p["b"])
    )
    assert "org/t005" not in rows and len(rows) == 19
    assert rows["org/t003"]["saturated"] and rows["org/t004"]["saturated"]


def test_two_identical_task_columns_correlate_at_one():
    """Tasks t001 and t002 read the same in every group, so r is 1 and not NaN."""
    out = group_statistics(*FIXTURES["edges"]())
    pair = next(
        p for p in out["task_corr"] if (p["a"], p["b"]) == ("org/t001", "org/t002")
    )
    assert pair["r"] == pytest.approx(1.0)


def test_when_every_reward_is_equal_no_pair_differs_and_nothing_correlates():
    """Five groups scoring 0.5 everywhere share one tier, p of 1 and no correlation."""
    out = group_statistics(*FIXTURES["flat"]())
    assert set(out["tiers"].values()) == {1}
    assert all(row["p_t"] == 1.0 for row in out["pairs"])
    assert all(p["r"] is None for p in out["task_corr"])


def record() -> None:
    """Write the digests of today's output for every fixture to the golden file."""
    fixtures = {n: digests(group_statistics(*f())) for n, f in sorted(FIXTURES.items())}
    GOLDEN.write_text(
        json.dumps({"digits": DIGITS, "fixtures": fixtures}, indent=1, sort_keys=True)
        + "\n"
    )


if __name__ == "__main__":
    record()
