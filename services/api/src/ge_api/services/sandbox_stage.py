"""What a running job is actually doing, read from the runner's durable handle."""

from __future__ import annotations

from enum import StrEnum

from pydantic import ValidationError

from ge_core.aws_batch.handle import AwsBatchHandle
from ge_core.config import RunnerEnvironment
from ge_core.gcp_batch.handle import BatchPhase, GcpBatchHandle
from ge_core.ports.runner import RunStatus


class SandboxStage(StrEnum):
    #: 427: submit deferred this job's registry liveness probe to the worker.
    CHECKING_IMAGES = "checking_images"
    #: 422: this job is held on the dataset image publish it started.
    PUBLISHING = "publishing"
    PLACING = "placing"
    #: Waiting on quota or a reservation; no VM secured yet (183).
    ACQUIRING_CAPACITY = "acquiring_capacity"
    #: A VM is secured and Batch is booting it; the container has not started.
    BOOTING = "booting"
    RUNNING = "running"
    GRADING = "grading"


#: Earliest first: a task with several live jobs reports the least advanced one.
STAGE_ORDER = (
    SandboxStage.CHECKING_IMAGES,
    SandboxStage.PUBLISHING,
    SandboxStage.PLACING,
    SandboxStage.ACQUIRING_CAPACITY,
    SandboxStage.BOOTING,
    SandboxStage.RUNNING,
    SandboxStage.GRADING,
)

_NOT_YET_RUNNING = frozenset(
    {None, "", "QUEUED", "SCHEDULED", "SUBMITTED", "PENDING", "RUNNABLE", "STARTING"}
)


def sandbox_stage(
    environment: str,
    status: RunStatus,
    external_ref: str | None,
    *,
    preflight_pending: bool = False,
    publish_pending: bool = False,
) -> SandboxStage | None:
    """None unless the job is live or held on a submit pre-flight stage (427,
    422); docker jobs are running the moment they are live."""
    # A claim commits RUNNING before either check runs, so both hold stages
    # apply to a claimed job too (427 Codex).
    if status in (RunStatus.PENDING, RunStatus.RUNNING):
        if preflight_pending:
            return SandboxStage.CHECKING_IMAGES
        if publish_pending:
            return SandboxStage.PUBLISHING
    if status is RunStatus.PENDING:
        return None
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
        # frvNx: a quota wait with no Batch job is capacity acquisition, not placing.
        if handle.agent.quota_held_at is not None:
            return SandboxStage.ACQUIRING_CAPACITY
        return SandboxStage.PLACING
    if handle.agent.state in _NOT_YET_RUNNING:
        # A reservation hold (or, for on-demand, Batch's own RUNNING event)
        # marks capacity secured; only reserve-then-run sees this pre-RUNNING.
        if handle.agent.capacity_acquired_at is not None:
            return SandboxStage.BOOTING
        return SandboxStage.ACQUIRING_CAPACITY
    return SandboxStage.RUNNING


def earliest_stage(stages: list[SandboxStage | None]) -> SandboxStage | None:
    live = [stage for stage in stages if stage is not None]
    if not live:
        return None
    return min(live, key=STAGE_ORDER.index)
