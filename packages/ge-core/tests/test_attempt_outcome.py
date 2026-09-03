"""Ticket 166: the agent phase is classified from typed evidence, never from a
reward's value or a substring in the trajectory."""

from __future__ import annotations

import json
from pathlib import Path

from ge_core.harbor.attempt_outcome import (
    AGENT_NO_MODEL_CALLS,
    classify_agent_phase,
    collect_agent_final_message,
    trajectory_final_message,
)

FINISHED = {"started_at": "2026-09-03T17:32:58Z", "finished_at": "2026-09-03T17:33:38Z"}


def _result(**usage: object) -> dict[str, object]:
    return {
        "agent_result": {
            "n_input_tokens": 0,
            "n_cache_tokens": 0,
            "n_output_tokens": 0,
            "cost_usd": None,
            **usage,
        },
        "agent_execution": FINISHED,
        "exception_info": None,
        "verifier_result": {"rewards": {"reward": 0.0}},
    }


def test_zero_usage_on_a_finished_agent_phase_is_a_failed_attempt() -> None:
    """Live 2026-09-03: goose printed a gateway error, exited 0, and the verifier
    scored the empty answer 0. The attempt failed before any model call."""
    failure = classify_agent_phase(_result(), final_message="Network error")
    assert failure is not None
    assert (failure.phase, failure.code, failure.retryable) == (
        "agent",
        AGENT_NO_MODEL_CALLS,
        True,
    )
    assert failure.message == "Network error"
    assert failure.projection()["code"] == AGENT_NO_MODEL_CALLS


def test_any_model_call_is_not_a_failure_whatever_the_reward_says() -> None:
    assert classify_agent_phase(_result(n_output_tokens=1)) is None
    assert classify_agent_phase(_result(n_input_tokens=12)) is None


def test_unknown_usage_proves_nothing() -> None:
    """A harness that does not count tokens must not be read as never calling."""
    assert classify_agent_phase(_result(n_output_tokens=None)) is None
    result = _result()
    del result["agent_result"]["n_cache_tokens"]  # type: ignore[attr-defined]
    assert classify_agent_phase(result) is None
    assert (
        classify_agent_phase({"agent_result": {}, "agent_execution": FINISHED}) is None
    )


def test_an_unfinished_phase_or_a_harbor_exception_is_left_to_its_own_path() -> None:
    running = _result()
    running["agent_execution"] = {
        "started_at": "2026-09-03T17:32:58Z",
        "finished_at": None,
    }
    assert classify_agent_phase(running) is None
    raised = _result()
    raised["exception_info"] = {"exception_type": "RewardFileNotFoundError"}
    assert classify_agent_phase(raised) is None


def test_final_message_is_the_last_step_text_bounded(tmp_path: Path) -> None:
    document = {
        "steps": [
            {"step_id": 1, "source": "user", "message": "task"},
            {
                "step_id": 2,
                "source": "agent",
                "message": "  Network error:\n could not connect  ",
            },
            {"step_id": 3, "source": "agent", "message": ""},
        ]
    }
    assert trajectory_final_message(document) == "Network error: could not connect"
    long = {"steps": [{"message": "x" * 900}]}
    assert len(trajectory_final_message(long) or "") == 500
    assert trajectory_final_message({"steps": "nope"}) is None
    (tmp_path / "agent").mkdir()
    (tmp_path / "agent" / "trajectory.json").write_text(json.dumps(document))
    assert collect_agent_final_message(tmp_path) == "Network error: could not connect"
    assert collect_agent_final_message(tmp_path / "missing") is None
