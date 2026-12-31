"""Unit contracts for flattening Harbor reward dimensions."""

from __future__ import annotations

from ge_core.harbor.reward_dimensions import (
    collect_reward_dimensions,
    is_fatal_egress_trial,
)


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

    assert is_fatal_egress_trial(payload) is True
    dimensions, authoritative = collect_reward_dimensions(payload)

    assert dimensions == {}
    assert authoritative is False


def test_fatal_egress_step_only_error_drops_prior_step_rewards() -> None:
    """A step-only EgressPolicyFatalError voids prior step rewards fail-closed."""
    payload = {
        "verifier_result": {"rewards": {"reward": 1.0}},
        "reward_valid": False,
        "exception_info": None,
        "step_results": [
            {
                "step_name": "step1",
                "verifier_result": {"rewards": {"reward": 1.0, "sub": 0.5}},
                "exception_info": None,
            },
            {
                "step_name": "step2",
                "verifier_result": None,
                "exception_info": {
                    "exception_type": "EgressPolicyFatalError",
                    "exception_message": "egress policy failed",
                },
            },
        ],
    }

    assert is_fatal_egress_trial(payload) is True
    dimensions, authoritative = collect_reward_dimensions(payload)

    assert dimensions == {}
    assert authoritative is False


def test_duplicate_and_unnamed_steps_avoid_explicit_names() -> None:
    """Ordinal fallbacks leave an explicitly named step its own reward."""
    steps = [
        {"step_name": name, "verifier_result": {"rewards": {"value": score}}}
        for score, name in enumerate(("check", "check", None, "check[1]", "step[3]"))
    ]
    dimensions, _ = collect_reward_dimensions({"step_results": steps})
    assert dimensions == {
        "@check[1]/value": 0,
        "check[2]/value": 1,
        "@step[3]/value": 2,
        "check[1]/value": 3,
        "step[3]/value": 4,
    }


def test_declared_seat_scores_are_no_team_dimension_on_the_trial_or_a_step() -> None:
    """Seat keys leave the root and step maps, and a bad one fails no team grade."""
    seats = {"seat_scores/agent1": 0.0, "seat_scores/agent2": None}
    declared = {"reward": 0.5, "seat_scores_v1": 1, **seats}
    undeclared = {"reward": 1, "seat_scores/agent1": 0.25}
    payload = {
        "verifier_result": {"rewards": declared},
        "step_results": [
            {"step_name": "plan", "verifier_result": {"rewards": declared}},
            {"step_name": "build", "verifier_result": {"rewards": undeclared}},
        ],
    }
    assert collect_reward_dimensions(payload) == (
        {
            "reward": 0.5,
            "plan/reward": 0.5,
            "build/reward": 1.0,
            "build/seat_scores/agent1": 0.25,
        },
        True,
    )
