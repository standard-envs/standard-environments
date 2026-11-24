"""Stored own-key quotes compare at one scale, so a float rebuild is the same quote."""

from decimal import Decimal
from types import SimpleNamespace

from ge_api.services.jobs import (
    _incompatible_active_fields,
    same_stored_estimate,
    stored_estimate_rose,
)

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


def _active_job(*, estimated: float, credential_id: str | None) -> SimpleNamespace:
    """One replay target, own-key when it carries a credential."""
    route = None
    if credential_id is not None:
        route = SimpleNamespace(
            model=None,
            upstream_model=None,
            gateway_id="gateway",
            entry_model=None,
            judge_model=None,
            model_quantization=None,
            judge_model_quantization=None,
            credential_id=credential_id,
            model_sampling=None,
            judge_model_sampling=None,
            model_context_length=None,
            judge_model_context_length=None,
            model_load_settings=None,
            token_id="minted",
            credential_secret_ref=None,
        )
    return SimpleNamespace(
        gateway_route=route,
        harbor_job_config={},
        environment="local",
        environment_kwargs=None,
        wait_reason=None,
        estimated_usd=estimated,
        model_route=None,
        max_attempts=1,
        litellm_key=None,
        credentials=[],
        env=[],
    )


def test_replay_accepts_an_own_key_float_rebuild_and_refuses_an_ordinary_one() -> None:
    """The 409 decision uses the scale for an own-key route and exact compare otherwise.
    A caller-supplied estimate that only differs past 1e-8 stays a different job."""
    stored = (0.00001875 + 0.000075) * _TOKENS
    rebuilt = float(Decimal(_TOKENS) * (Decimal("0.00001875") + Decimal("0.000075")))

    def fields(credential_id: str | None, fresh: float) -> list[str]:
        """The replay fields for one stored estimate and one rebuilt estimate."""
        return _incompatible_active_fields(
            _active_job(estimated=stored, credential_id=credential_id),
            config={},
            environment="local",
            estimated_usd=fresh,
            max_attempts=1,
            litellm_key=None,
            bindings={},
            env_rows=[],
            model_route=None,
        )

    assert "estimated_usd" not in fields("credential", rebuilt)
    assert "estimated_usd" in fields(None, rebuilt)
    assert "estimated_usd" in fields("credential", 1.76)
