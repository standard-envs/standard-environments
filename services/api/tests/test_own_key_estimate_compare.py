"""Stored own-key quotes compare at one scale, so a float rebuild is the same quote."""

from decimal import Decimal

from ge_api.services.jobs import same_stored_estimate, stored_estimate_rose

_TOKENS = 100_000
_PAIRS = (
    (Decimal("0.00001875"), Decimal("0.000075")),
    (Decimal("0.0000025"), Decimal("0.000015")),
)


def test_fee_free_rebuild_matches_the_stored_float_quote() -> None:
    """A resubmit and a multi-task pledge treat these rebuilds as the admitted quote.
    Each pair is the old float product beside the shared attempt budget."""
    for rate_in, rate_out in _PAIRS:
        stored = (float(rate_in) + float(rate_out)) * _TOKENS
        rebuilt = float(Decimal(_TOKENS) * (rate_in + rate_out))
        assert stored != rebuilt
        assert same_stored_estimate(stored, rebuilt)
        assert not stored_estimate_rose(rebuilt, stored)
    assert stored_estimate_rose(1.76, 1.75)
