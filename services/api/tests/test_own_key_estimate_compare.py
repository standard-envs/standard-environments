"""Stored own-key quotes compare at one scale, so a float rebuild is the same quote."""

from decimal import Decimal
from types import SimpleNamespace

from ge_api.services.jobs import (
    _incompatible_active_fields,
    same_stored_estimate,
    stored_estimate_rose,
)
from ge_core.models.load_settings import configuration_settings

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


def test_a_huge_own_key_estimate_compares_without_raising() -> None:
    """A finite estimate past the decimal context still compares.
    Replay then refuses it instead of raising."""
    assert same_stored_estimate(1e20, 1e20)
    assert not same_stored_estimate(1e20, 1.0)
    assert stored_estimate_rose(1e20, 1.0)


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
            is_byok=True,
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


def _gateway_identity(job: SimpleNamespace) -> tuple | None:
    """The replay identity the stored route already carries."""
    route = job.gateway_route
    if route is None:
        return None
    return (
        route.gateway_id,
        route.entry_model,
        route.judge_model,
        route.model_quantization,
        route.judge_model_quantization,
        route.credential_id,
        route.upstream_model,
        route.model_sampling or None,
        route.judge_model_sampling or None,
        route.model_context_length,
        route.judge_model_context_length,
        configuration_settings(route.model_load_settings),
        tuple(sorted(job.harbor_job_config.get("gateway_compaction") or ())),
    )


def test_replay_accepts_an_own_key_float_rebuild_and_refuses_an_ordinary_one() -> None:
    """Own-key replay uses the scale, and a matching route is not a gateway conflict."""
    stored = (0.00001875 + 0.000075) * _TOKENS
    rebuilt = float(Decimal(_TOKENS) * (Decimal("0.00001875") + Decimal("0.000075")))

    def fields(credential_id: str | None, fresh: float) -> list[str]:
        """The replay fields for one stored estimate and one rebuilt estimate."""
        job = _active_job(estimated=stored, credential_id=credential_id)
        return _incompatible_active_fields(
            job,
            config={},
            environment="local",
            estimated_usd=fresh,
            max_attempts=1,
            litellm_key=None,
            bindings={},
            env_rows=[],
            model_route=None,
            gateway_route_identity=_gateway_identity(job),
        )

    matching = fields("credential", rebuilt)
    assert "estimated_usd" not in matching
    assert "gateway_route" not in matching
    assert "estimated_usd" in fields(None, rebuilt)
    assert "estimated_usd" in fields("credential", 1.76)


def _replay_fields(stored: dict, fresh: dict) -> list[str]:
    """The replay fields for one stored pledge config and one resubmit."""
    job = _active_job(estimated=1.0, credential_id="credential")
    job.harbor_job_config = stored
    return _incompatible_active_fields(
        job,
        config=fresh,
        environment="local",
        estimated_usd=1.0,
        max_attempts=1,
        litellm_key=None,
        bindings={},
        env_rows=[],
        model_route=None,
        gateway_route_identity=_gateway_identity(job),
    )


def test_a_pre_deploy_pledge_without_trial_count_still_replays() -> None:
    """A held pledge stored before trial_count matches a resubmit that only adds it.
    A different token allowance, or a count the pledge already stored, still refuses."""
    budget = {
        "base_estimated_usd": 1.0,
        "estimated_tokens": 100_000,
        "additional_estimated_usd": 0.0,
    }
    stored = {"agents": ["goose"], "n_attempts": 1, "ge_own_key_budget": budget}
    fresh = {
        "agents": ["goose"],
        "n_attempts": 1,
        "ge_own_key_budget": {**budget, "trial_count": 2},
    }
    assert "agents/models/task fanout" not in _replay_fields(stored, fresh)
    assert "trial_count" not in stored["ge_own_key_budget"]
    changed_tokens = {
        **fresh,
        "ge_own_key_budget": {
            **fresh["ge_own_key_budget"],
            "estimated_tokens": 100_001,
        },
    }
    assert "agents/models/task fanout" in _replay_fields(stored, changed_tokens)
    recorded = {
        **stored,
        "ge_own_key_budget": {**budget, "trial_count": 1},
    }
    assert "agents/models/task fanout" in _replay_fields(recorded, fresh)
