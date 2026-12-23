"""How attempts sort and add up when a number is missing (R15-R18)."""

from __future__ import annotations


def test_a_real_zero_sorts_above_a_missing_number() -> None:
    """PR 1053 review: an attempt priced at 0 cents ranks above one with no estimate."""
    from types import SimpleNamespace

    from ge_api.services.compute_usage import _SORTS

    priced = SimpleNamespace(
        estimate=SimpleNamespace(cents=0), billed=SimpleNamespace(cents=0)
    )
    missing = SimpleNamespace(
        estimate=SimpleNamespace(cents=None), billed=SimpleNamespace(cents=None)
    )
    for sort in ("estimate", "billed"):
        assert _SORTS[sort](priced) > _SORTS[sort](missing)


def test_a_group_counts_its_unmatched_attempts_beside_its_sums() -> None:
    """PR 1053 review: an attempt whose bill never matched adds 0 to the billed sum, so
    the group counts it, and the page never shows that 0 as a known amount."""
    from types import SimpleNamespace

    from ge_api.services.compute_usage import Number, NumberState, Totals

    view = SimpleNamespace(
        close=object(),
        estimate=Number(40, NumberState.VALUE),
        billed=Number(None, NumberState.UNMATCHED),
        allocated=Number(45, NumberState.VALUE),
        parts={},
        charge_cents=None,
    )
    totals = Totals()
    totals.add(view)  # type: ignore[arg-type]

    assert (totals.billed_cents, totals.unmatched) == (0, 1)


def test_a_negative_billed_adjustment_sorts_above_a_missing_number() -> None:
    """PR 1053 review: a restatement can leave an attempt billed below zero, and that
    known amount still ranks above one with no billed number."""
    from types import SimpleNamespace

    from ge_api.services.compute_usage import _SORTS

    negative = SimpleNamespace(billed=SimpleNamespace(cents=-500))
    missing = SimpleNamespace(billed=SimpleNamespace(cents=None))
    assert _SORTS["billed"](negative) > _SORTS["billed"](missing)
