"""Payload builders shared by the regrade and run-group retry decision tests."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from harbor.models.trial.result import ExceptionInfo, StepResult

from ge_core.harbor.attempt_outcome import AGENT_ENVIRONMENT_ERROR, AttemptFailure
from ge_core.ports.identity import Principal, Role

FAILED_REFUSAL = "source agent failed; rerun the agent"
FINISHED = "2026-11-21T00:00:00Z"


def ran(**extra: Any) -> dict[str, Any]:
    """A trial payload whose agent finished, reached a model and recorded its result."""
    return {
        "agent_result": {
            "n_input_tokens": 120,
            "n_cache_tokens": 0,
            "n_output_tokens": 40,
        },
        "agent_execution": {"finished_at": FINISHED},
        "exception_info": None,
        **extra,
    }


def failed() -> dict[str, Any]:
    """A finished agent's payload with the agent failure ingest stores beside it."""
    failure = AttemptFailure("agent", AGENT_ENVIRONMENT_ERROR, "sandbox exited", False)
    return ran(_ge_attempt_failure=failure.projection())


def _exception(kind: str, message: str) -> ExceptionInfo:
    """Harbor's record of an exception of *kind* raised with *message*."""
    return ExceptionInfo(
        exception_type=kind,
        exception_message=message,
        exception_traceback=f"Traceback (most recent call last):\n{kind}: {message}",
        occurred_at=datetime.fromisoformat(FINISHED),
    )


def raised(kind: str, message: str = "raised") -> dict[str, Any]:
    """A trial's `exception_info` for *kind*, as Harbor's trial result serializes it."""
    return _exception(kind, message).model_dump(mode="json")


def step_raised(kind: str, message: str = "raised") -> dict[str, Any]:
    """One `step_results` entry whose step raised *kind*, as Harbor serializes it."""
    step = StepResult(step_name="solve", exception_info=_exception(kind, message))
    return step.model_dump(mode="json")


def principal(user_id: str = "user-1") -> Principal:
    """A signed-in contributor."""
    return Principal(user_id=user_id, role=Role.CONTRIBUTOR)
