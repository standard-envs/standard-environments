"""Shared ticket-223 lifecycle workflow for durable Harbor runs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Literal

from temporalio import workflow
from temporalio.common import RetryPolicy

_TIMEOUT = timedelta(hours=24)
_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=2),
    maximum_attempts=5,
)


@dataclass(frozen=True)
class RunWorkflowInput:
    """Durable identities only; resolved credential material never enters history."""

    run_id: str
    submission_id: str


@dataclass(frozen=True)
class RunPlan:
    round_total: int


@dataclass(frozen=True)
class RoundInput:
    run_id: str
    submission_id: str
    ordinal: int


@dataclass(frozen=True)
class RoundHandle:
    ordinal: int
    external_id: str


@dataclass(frozen=True)
class RoundOutcome:
    ordinal: int
    status: Literal["completed", "failed", "cancelled"]


@dataclass(frozen=True)
class RunWorkflowResult:
    status: Literal["succeeded", "failed", "cancelled"]
    completed_rounds: int


async def _execute[Result](
    name: str, argument: object, result_type: type[Result]
) -> Result:
    return await workflow.execute_activity(
        name,
        argument,
        start_to_close_timeout=_TIMEOUT,
        retry_policy=_RETRY,
        result_type=result_type,
    )


@workflow.defn
class RunWorkflow:
    def __init__(self) -> None:
        self._cancel_requested = False
        self._completed_rounds = 0

    @workflow.signal
    def request_cancel(self) -> None:
        self._cancel_requested = True

    @workflow.query
    def progress(self) -> int:
        return self._completed_rounds

    @workflow.run
    async def run(self, request: RunWorkflowInput) -> RunWorkflowResult:
        terminal_status: Literal["succeeded", "failed", "cancelled"] = "succeeded"
        try:
            plan = await _execute("run_prepare_inputs", request, RunPlan)
            await _execute("run_preflight_sandbox", request, type(None))
            for ordinal in range(plan.round_total):
                if self._cancel_requested:
                    break
                round_input = RoundInput(
                    run_id=request.run_id,
                    submission_id=request.submission_id,
                    ordinal=ordinal,
                )
                await _execute("run_check_ceiling", round_input, type(None))
                handle = await _execute("run_launch_round", round_input, RoundHandle)
                outcome = await _execute("run_await_round", handle, RoundOutcome)
                await _execute("run_ingest_round", outcome, type(None))
                self._completed_rounds += 1
                if outcome.status != "completed":
                    terminal_status = outcome.status
                    break
        finally:
            await _execute("run_discard_secrets", request, type(None))
        return RunWorkflowResult(
            status="cancelled" if self._cancel_requested else terminal_status,
            completed_rounds=self._completed_rounds,
        )


__all__ = [
    "RoundHandle",
    "RoundInput",
    "RoundOutcome",
    "RunPlan",
    "RunWorkflow",
    "RunWorkflowInput",
    "RunWorkflowResult",
]
