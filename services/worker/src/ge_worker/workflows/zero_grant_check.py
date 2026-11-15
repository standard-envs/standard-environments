"""The per-account grant check, run once by the deployment that adds Zero's grants."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from temporalio import workflow

with workflow.unsafe.imports_passed_through():
    from ge_worker.workflows.retry import RESTART_SAFE


@dataclass(frozen=True)
class ZeroGrantCheckInput:
    """How often the check must report that it is still alive."""

    heartbeat_seconds: float = 120.0


@workflow.defn(name="ZeroGrantCheckWorkflow")
class ZeroGrantCheckWorkflow:
    """One check over every account; a retry resumes after the last account its
    heartbeat reported, so a worker restart costs at most one account."""

    @workflow.run
    async def run(self, request: ZeroGrantCheckInput) -> int:
        """Run the check to its end and return its mismatches."""
        return await workflow.execute_activity(
            "zero_grant_account_check",
            # Temporal needs a deadline per attempt; a passed one retries from the last
            # heartbeat, so the check finishes however long it runs.
            start_to_close_timeout=timedelta(hours=1),
            heartbeat_timeout=timedelta(seconds=request.heartbeat_seconds),
            retry_policy=RESTART_SAFE,
            result_type=int,
        )


__all__ = ["ZeroGrantCheckInput", "ZeroGrantCheckWorkflow"]
