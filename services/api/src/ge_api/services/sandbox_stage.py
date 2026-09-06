"""What a running job is actually doing, read from the runner's durable handle."""

from __future__ import annotations

from enum import StrEnum

from pydantic import ValidationError

from ge_core.aws_batch.handle import AwsBatchHandle
from ge_core.config import RunnerEnvironment
from ge_core.gcp_batch.handle import BatchPhase, GcpBatchHandle
from ge_core.ports.runner import RunStatus


class SandboxStage(StrEnum):
    PLACING = "placing"
    SCHEDULED = "scheduled"
    RUNNING = "running"
    GRADING = "grading"


#: Earliest first: a task with several live jobs reports the least advanced one.
STAGE_ORDER = (
    SandboxStage.PLACING,
    SandboxStage.SCHEDULED,
    SandboxStage.RUNNING,
    SandboxStage.GRADING,
)

_NOT_YET_RUNNING = frozenset(
    {None, "", "QUEUED", "SCHEDULED", "SUBMITTED", "PENDING", "RUNNABLE", "STARTING"}
)


def sandbox_stage(
    environment: str, status: RunStatus, external_ref: str | None
) -> SandboxStage | None:
    """None unless the job is live; docker jobs are running the moment they are live."""
    if status is not RunStatus.RUNNING:
        return None
    if (
        environment
        not in {RunnerEnvironment.GCPBATCH.value, RunnerEnvironment.AWSBATCH.value}
        or not external_ref
    ):
        return SandboxStage.RUNNING
    try:
        handle = (
            AwsBatchHandle.model_validate_json(external_ref)
            if environment == RunnerEnvironment.AWSBATCH.value
            else GcpBatchHandle.model_validate_json(external_ref)
        )
    except ValidationError:
        return SandboxStage.RUNNING
    if handle.phase is BatchPhase.GRADER:
        return SandboxStage.GRADING
    if handle.agent.job_name is None:
        return SandboxStage.PLACING
    if handle.agent.state in _NOT_YET_RUNNING:
        return SandboxStage.SCHEDULED
    return SandboxStage.RUNNING


def earliest_stage(stages: list[SandboxStage | None]) -> SandboxStage | None:
    live = [stage for stage in stages if stage is not None]
    if not live:
        return None
    return min(live, key=STAGE_ORDER.index)
