"""Unit contracts for flattening Harbor reward dimensions."""

from __future__ import annotations

from ge_core.harbor.reward_dimensions import collect_reward_dimensions


def test_fatal_egress_trial_error_drops_prior_step_rewards() -> None:
    """A trial voided by EgressPolicyFatalError never counts prior step rewards."""
    payload = {
        "verifier_result": None,
        "reward_valid": False,
        "exception_info": {
            "exception_type": "EgressPolicyFatalError",
            "exception_message": "egress policy failed",
        },
        "step_results": [
            {
                "step_name": "step1",
                "verifier_result": {"rewards": {"reward": 1.0, "sub": 0.5}},
                "exception_info": None,
            }
        ],
    }

    dimensions, authoritative = collect_reward_dimensions(payload)

    assert dimensions == {}
    assert authoritative is False
