"""`group_statistics` returns what it returned before PR 13 rewrote its hot spots, on
eleven seeded fixtures; as a script it takes `record` or `gap` (the default)."""

import hashlib
import json
import math
import platform
import random
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import scipy
from analyze_statistics_support import FIXTURES

from ge_api.services.analyze_statistics import (
    DUPLICATE_R,
    FLAT,
    _correlation_p,
    _pairs_correlation_p,
    group_statistics,
)

GOLDEN = Path(__file__).parent / "fixtures" / "analyze_statistics_golden.json"
#: Floats compare to this many significant digits: Mac and Linux BLAS (`corrcoef`) and
#: the Rasch fit differ in the later ones; the timing script's byte compare is exact.
DIGITS = 9
#: Fields compared with every digit: the marks and the chance count of duplicate tasks.
EXACT = ("task_corr_marks",)
#: The Rasch fit stops L-BFGS-B at its default tolerance, so its logits move with the
#: platform's libm and BLAS; these two fields are compared by `irt_gap`, not by digest.
IRT_FIELDS = ("irt_ability", "irt_difficulty")
#: Largest accepted `irt_gap`: 60 times the largest Mac-to-Linux gap, 1.6e-11 (arm64
#: macOS and x86_64 Linux, numpy 2.5.3, scipy 1.18.1, measured 2026-11-17).
IRT_RTOL = 1e-9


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
    """Per top-level field but the Rasch fit's, the sha256 of its JSON, keys sorted."""
    return {
        field: hashlib.sha256(
            json.dumps(
                value if field in EXACT else _rounded(value),
                sort_keys=True,
                allow_nan=False,
            ).encode()
        ).hexdigest()
        for field, value in out.items()
        if field not in IRT_FIELDS
    }


def irt_gap(got: Any, want: Any) -> float:
    """Largest |got - want| / max(|want|, 1) over the floats of two trees; infinite when
    their shape, keys, or any other value differ."""
    if isinstance(want, dict):
        if not isinstance(got, dict) or got.keys() != want.keys():
            return math.inf
        return max((irt_gap(got[k], v) for k, v in want.items()), default=0.0)
    if isinstance(want, list):
        if not isinstance(got, list) or len(got) != len(want):
            return math.inf
        return max((irt_gap(g, w) for g, w in zip(got, want, strict=True)), default=0.0)
    if isinstance(want, float):
        if not isinstance(got, float):
            return math.inf
        return abs(got - want) / max(abs(want), 1.0)
    return 0.0 if got == want else math.inf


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
def test_the_rasch_fit_stays_within_its_tolerance_of_the_recorded_values(name):
    """Both irt fields keep their keys and non-float values, and every float is within
    `IRT_RTOL` of the one recorded before PR 13."""
    recorded = json.loads(GOLDEN.read_text())["irt"][name]
    out = group_statistics(*FIXTURES[name]())
    assert irt_gap({f: out[f] for f in IRT_FIELDS}, recorded) <= IRT_RTOL


@pytest.mark.parametrize(("shift", "accepted"), [(0.5, True), (2.0, False)])
def test_the_irt_gap_rejects_a_value_moved_past_the_tolerance(shift, accepted):
    """One difficulty moved by half the tolerance passes, by twice it fails, and a
    dropped task fails."""
    want = json.loads(GOLDEN.read_text())["irt"]["10x147"]
    got = json.loads(json.dumps(want))
    task = sorted(got["irt_difficulty"])[0]
    base = want["irt_difficulty"][task]["difficulty"]
    got["irt_difficulty"][task]["difficulty"] = base + shift * IRT_RTOL * max(
        abs(base), 1
    )
    assert (irt_gap(got, want) <= IRT_RTOL) is accepted
    del got["irt_difficulty"][task]
    assert irt_gap(got, want) > IRT_RTOL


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


@pytest.mark.parametrize("threshold", [DUPLICATE_R, None])
@pytest.mark.parametrize("groups", [3, 5, 7, 8, 10, 14])
def test_counting_every_pair_together_gives_what_counting_each_pair_gave(
    groups, threshold
):
    """Seven groups or fewer count every ordering, more count 999 seeded ones; both give
    p and the chance share `_correlation_p` gives, on tied, mirrored and equal rows."""
    rng = random.Random(groups)
    x = np.array([[round(rng.random(), 1) for _ in range(groups)] for _ in range(40)])
    x[4], x[6], x[7], x[9] = x[3], 1 - x[5], 0.5, 2 * x[8]
    i, j = np.triu_indices(len(x), 1)
    keep = (x.std(axis=1) > FLAT)[i] & (x.std(axis=1) > FLAT)[j]
    i, j = i[keep], j[keep]
    p, reach = _pairs_correlation_p(x, i, j, threshold)
    alone_p, alone_reach = _correlation_p(x[i], x[j], threshold)
    assert np.array_equal(p, alone_p) and np.array_equal(reach, alone_reach)


def record() -> None:
    """Write the digests and the irt values of today's output for every fixture to the
    golden file."""
    outs = {n: group_statistics(*f()) for n, f in sorted(FIXTURES.items())}
    golden = {
        "digits": DIGITS,
        "fixtures": {n: digests(out) for n, out in outs.items()},
        "irt": {n: {f: out[f] for f in IRT_FIELDS} for n, out in outs.items()},
    }
    GOLDEN.write_text(json.dumps(golden, indent=1, sort_keys=True) + "\n")


def gap() -> None:
    """Print, per fixture, the largest `irt_gap` between this platform's irt values and
    the recorded ones, then the platform."""
    recorded = json.loads(GOLDEN.read_text())["irt"]
    worst = 0.0
    for name, make in sorted(FIXTURES.items()):
        out = group_statistics(*make())
        gaps = {f: irt_gap(out[f], recorded[name][f]) for f in IRT_FIELDS}
        worst = max(worst, *gaps.values())
        print(f"{name:10s}" + "".join(f" {f} {g:.3e}" for f, g in gaps.items()))
    print(f"largest {worst:.3e}  tolerance {IRT_RTOL:.0e}  {platform.platform()}")
    versions = f"numpy {np.__version__} scipy {scipy.__version__}"
    print(f"{platform.machine()} python {platform.python_version()} {versions}")


if __name__ == "__main__":
    {"record": record, "gap": gap}[sys.argv[1] if len(sys.argv) > 1 else "gap"]()
