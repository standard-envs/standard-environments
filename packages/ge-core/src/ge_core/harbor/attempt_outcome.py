"""Agent-phase outcome from typed Harbor evidence (ticket 166).

A harness that exits 0 after printing a gateway error leaves no exception in
Harbor's result; the only structured trace is a finished agent phase whose
usage counters are all exactly zero. That is a failed attempt, never a score."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, NamedTuple

#: Payload keys the platform writes; raw copies arriving from Harbor are stripped.
ATTEMPT_OUTCOME_KEY = "_ge_attempt_outcome"
ATTEMPT_FAILURE_KEY = "_ge_attempt_failure"
#: The one failed outcome this module can prove today.
AGENT_NO_MODEL_CALLS = "agent_no_model_calls"
#: Harbor's usage counters; every one must be present and zero to conclude.
USAGE_FIELDS = ("n_input_tokens", "n_cache_tokens", "n_output_tokens")
#: Detail shown inline to the operator; bounded before it is persisted.
MAX_MESSAGE_CHARS = 500
_MAX_TRAJECTORY_BYTES = 8 * 1024 * 1024

AttemptOutcome = Literal["failed"]


class AttemptFailure(NamedTuple):
    """Structured failure of one attempt: where, what, detail, and retryability."""

    phase: Literal["agent"]
    code: str
    message: str | None
    retryable: bool

    def projection(self) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
        }


def classify_agent_phase(
    trial_result: Mapping[str, Any], *, final_message: str | None = None
) -> AttemptFailure | None:
    """A finished agent phase with zero on every usage counter never reached a
    model. Unknown usage (any counter missing) proves nothing; a Harbor
    exception is already classified elsewhere."""
    if trial_result.get("exception_info"):
        return None
    agent_result = trial_result.get("agent_result")
    execution = trial_result.get("agent_execution")
    if not isinstance(agent_result, Mapping) or not isinstance(execution, Mapping):
        return None
    if execution.get("finished_at") is None:
        return None
    counts = [agent_result.get(field) for field in USAGE_FIELDS]
    if any(
        count is None or isinstance(count, bool) or not isinstance(count, (int, float))
        for count in counts
    ):
        return None
    if any(count != 0 for count in counts):
        return None
    return AttemptFailure("agent", AGENT_NO_MODEL_CALLS, final_message, True)


def trajectory_final_message(document: Mapping[str, Any]) -> str | None:
    """The last step's text from an ATIF trajectory, bounded. Detail only: the
    classifier never reads it."""
    steps = document.get("steps")
    if not isinstance(steps, list):
        return None
    for step in reversed(steps):
        if not isinstance(step, Mapping):
            continue
        text = step.get("message")
        if text is None:
            text = step.get("content")
        if isinstance(text, str) and text.strip():
            text = " ".join(text.split())
            return text[:MAX_MESSAGE_CHARS]
    return None


def collect_agent_final_message(trial_dir: Path) -> str | None:
    """Read `agent/trajectory.json` under a trial directory; absent is None."""
    path = trial_dir / "agent" / "trajectory.json"
    try:
        if not path.is_file() or path.stat().st_size > _MAX_TRAJECTORY_BYTES:
            return None
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, RecursionError):
        return None
    if not isinstance(document, Mapping):
        return None
    return trajectory_final_message(document)
