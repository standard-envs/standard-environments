"""Validation unit tests for Harbor gateway-smoke trial results."""

from __future__ import annotations

import json

import pytest

from ge_core.harbor.gateway_smoke_validation import (
    check_trial_reward,
    trial_agent_tokens,
)
from ge_core.harbor.harness_registry import gateway_smoke_proof_from_trial_result
from ge_core.ports.gateway_route import GatewayProtocol


def _successful_goose_trial() -> bytes:
    """Return one minimal passing Harbor trial payload for goose."""
    return json.dumps(
        {
            "id": "72f348f9-0c98-4ee0-85df-70d84b31b6ab",
            "finished_at": "2026-08-30T15:00:00Z",
            "exception_info": None,
            "verifier_result": {"rewards": {"reward": 1.0}},
            "agent_info": {
                "name": "goose",
                "model_info": {
                    "provider": "openai",
                    "name": "openrouter/inclusionai/ling-3.0-flash-fin:free",
                },
            },
            "agent_result": {"n_input_tokens": 12, "n_output_tokens": 3},
            "config": {
                "agent": {
                    "name": "goose",
                    "model_name": (
                        "openai/openrouter/inclusionai/ling-3.0-flash-fin:free"
                    ),
                }
            },
        }
    ).encode()


@pytest.mark.parametrize(
    ("verifier_result", "trial_extra", "expected_fragment"),
    [
        ({"rewards": {"reward": 0.0}}, {}, "reward=0.0"),
        ({"rewards": {"reward": 0.25}}, {}, "reward=0.25"),
        ({"rewards": {"reward": None}}, {}, "reward=None"),
        ({"rewards": {"reward": True}}, {}, "reward=True"),
        ({"rewards": {"reward": "sk-secret-value"}}, {}, "reward=<str>"),
        (None, {}, "reward=None"),
        ({"rewards": {"reward": 1.0}, "reward_valid": False}, {}, "reward_valid=False"),
        ({"rewards": {"reward": 1.0}}, {"reward_valid": False}, "reward_valid=False"),
        ({"rewards": {"reward": 10**1000}}, {}, "reward=<int overflow>"),
        ({"rewards": {"reward": -(10**1000)}}, {}, "reward=<int overflow>"),
        (
            {"rewards": {"reward": 10**1000}, "reward_valid": False},
            {},
            "reward=<int overflow> (reward_valid=False)",
        ),
    ],
)
def test_gateway_smoke_refuses_non_passing_reward_and_names_value(
    verifier_result, trial_extra, expected_fragment
) -> None:
    """Only an explicitly valid reward of 1.0 may produce a smoke proof."""
    trial = json.loads(_successful_goose_trial())
    trial["verifier_result"] = verifier_result
    trial.update(trial_extra)

    with pytest.raises(ValueError) as exc_info:
        gateway_smoke_proof_from_trial_result(
            json.dumps(trial).encode(),
            harness="goose",
            gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
            protocol=GatewayProtocol.OPENAI_COMPATIBLE,
        )

    assert "reward" in str(exc_info.value)
    assert expected_fragment in str(exc_info.value)
    assert "sk-secret-value" not in str(exc_info.value)


def test_check_trial_reward_refuses_huge_int_beyond_str_digit_limit() -> None:
    """An integer beyond Python's int-to-str digit cap still raises invalid reward."""
    trial = {"verifier_result": {"rewards": {"reward": 10**5000}}}

    with pytest.raises(ValueError, match="reward=<int overflow>"):
        check_trial_reward(trial)


def test_gateway_smoke_refuses_exception_without_leaking_secret_message() -> None:
    """Exception errors name the exception type without echoing raw messages."""
    trial = json.loads(_successful_goose_trial())
    trial["exception_info"] = {
        "exception_type": "AgentTimeoutError",
        "exception_message": "Authorization: Bearer sk-secret-leak",
    }

    with pytest.raises(ValueError) as exc_info:
        gateway_smoke_proof_from_trial_result(
            json.dumps(trial).encode(),
            harness="goose",
            gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
            protocol=GatewayProtocol.OPENAI_COMPATIBLE,
        )

    assert "exception=AgentTimeoutError" in str(exc_info.value)
    assert "sk-secret-leak" not in str(exc_info.value)


@pytest.mark.parametrize(
    ("bad_type", "forbidden"),
    [
        ("sk-secret-type-token", "sk-secret-type-token"),
        ("\x1b[31mSpoofedError\x1b[0m", "\x1b"),
        ("RuntimeError with spaces", "spaces"),
    ],
    ids=("key-shaped", "ansi-escape", "whitespace"),
)
def test_gateway_smoke_redacts_unsafe_exception_type_labels(
    bad_type: str, forbidden: str
) -> None:
    """Key-shaped, whitespace, or control-sequence exception types become present."""
    trial = json.loads(_successful_goose_trial())
    trial["exception_info"] = {"exception_type": bad_type}

    with pytest.raises(ValueError) as exc_info:
        gateway_smoke_proof_from_trial_result(
            json.dumps(trial).encode(),
            harness="goose",
            gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
            protocol=GatewayProtocol.OPENAI_COMPATIBLE,
        )

    message = str(exc_info.value)
    assert "exception=present" in message
    assert forbidden not in message


def test_gateway_smoke_preserves_long_exception_type_name() -> None:
    """Long exception class names are kept verbatim rather than dropped by a cap."""
    long_type = "CustomHarborAdapterTransportVerificationTimeoutException" * 2
    trial = json.loads(_successful_goose_trial())
    trial["exception_info"] = {"exception_type": long_type}

    with pytest.raises(ValueError) as exc_info:
        gateway_smoke_proof_from_trial_result(
            json.dumps(trial).encode(),
            harness="goose",
            gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
            protocol=GatewayProtocol.OPENAI_COMPATIBLE,
        )

    assert f"exception={long_type}" in str(exc_info.value)


@pytest.mark.parametrize(
    ("agent_result", "expected"),
    [
        ({"n_input_tokens": 12, "n_output_tokens": 3}, 15),
        ({"n_input_tokens": 0, "n_output_tokens": 0}, 0),
        ({"n_input_tokens": None, "n_output_tokens": None}, 0),
        ({"n_input_tokens": True, "n_output_tokens": False}, 0),
        (
            {
                "n_input_tokens": 0,
                "n_output_tokens": 0,
                "model_usage": {"m": {"prompt_tokens": 40, "completion_tokens": 7}},
            },
            47,
        ),
        (
            {
                "n_input_tokens": None,
                "n_output_tokens": None,
                "model_usage": {"m": {"n_input_tokens": 10, "n_output_tokens": 5}},
            },
            15,
        ),
        (
            {
                "n_input_tokens": 0,
                "n_output_tokens": 0,
                "model_usage": {
                    "first": {"prompt_tokens": 0, "completion_tokens": 0},
                    "second": {"input_tokens": 11, "output_tokens": 4},
                },
            },
            15,
        ),
    ],
)
def test_trial_agent_tokens_counts_top_level_and_model_usage(
    agent_result, expected
) -> None:
    """Token counting sums positive non-bool top-level or per-model usage."""
    trial = json.loads(_successful_goose_trial())
    trial["agent_result"] = agent_result
    assert trial_agent_tokens(json.dumps(trial).encode()) == expected
