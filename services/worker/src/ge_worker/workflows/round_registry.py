"""One registrar per burst of round-registry marks, registering every marked dataset."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from temporalio import workflow

with workflow.unsafe.imports_passed_through():
    from ge_worker.workflows.retry import RESTART_SAFE

#: The wait before each pass, so a burst of marking commits shares one pass; it is the
#: replaced reconcile row's 5-minute period, so no deployment runs more passes.
# polling-allowed: event-batch RoundRegistryWorkflow.run one wait after an ask
REGISTRY_GAP = timedelta(minutes=5)


@dataclass(frozen=True)
class RoundRegistryInput:
    """How often the pass reports that it is alive."""

    heartbeat_seconds: float = 120.0


@workflow.defn(name="RoundRegistryWorkflow")
class RoundRegistryWorkflow:
    """One ID per deployment makes this its one registrar: an ask during a pass runs
    one more pass, and with none the workflow ends until the next mark."""

    def __init__(self) -> None:
        """No ask has arrived yet."""
        self.asked = False

    @workflow.signal
    def ask(self) -> None:
        """Register once more after the current pass."""
        self.asked = True

    @workflow.run
    async def run(self, request: RoundRegistryInput) -> None:
        """Wait out the gap and register, until a pass saw no ask."""
        while True:
            # Review finding (Codex Security P2) shown invalid: asks grow one run's
            # history, but no incident on this workflow backs a cap (Code rule 12).
            # A run the server ends at its hard limit leaves its marks, as a lost ask
            # does, for the next mark's pass or the next process start.
            if workflow.info().is_continue_as_new_suggested():
                workflow.continue_as_new(request)
            await workflow.sleep(REGISTRY_GAP)
            # A mark committed before this line is read by the pass about to run.
            self.asked = False
            # Retried until it lands: a failed dataset keeps its marks for the next try.
            await workflow.execute_activity(
                "housekeeping",
                "register_completed_rounds",
                start_to_close_timeout=timedelta(minutes=30),
                heartbeat_timeout=timedelta(seconds=request.heartbeat_seconds),
                retry_policy=RESTART_SAFE,
            )
            if not self.asked:
                return


__all__ = ["RoundRegistryInput", "RoundRegistryWorkflow"]
