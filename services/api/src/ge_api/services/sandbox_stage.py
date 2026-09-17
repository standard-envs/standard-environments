"""What a running job is actually doing, read from the runner's durable handle."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import ValidationError

from ge_core.aws_batch.handle import AwsBatchHandle, AwsPhaseRecord
from ge_core.config import RunnerEnvironment
from ge_core.gcp_batch.handle import BatchPhase, GcpBatchHandle, PhaseRecord
from ge_core.ports.runner import RunStatus


class SandboxStage(StrEnum):
    PLACING = "placing"
    #: Waiting on quota or a reservation; no VM secured yet (183).
    ACQUIRING_CAPACITY = "acquiring_capacity"
    #: A VM is secured and Batch is booting it; the container has not started.
    BOOTING = "booting"
    RUNNING = "running"
    GRADING = "grading"


#: Which VM a stage was observed on (428): a plain run collapses the grader
#: phase to `GRADING` regardless of its own placement; a run group's progress
#: needs to tell "grader booting" from "grader waiting on quota" apart.
SandboxPhase = Literal["agent", "grader"]

#: Earliest first: a task with several live jobs reports the least advanced one.
STAGE_ORDER = (
    SandboxStage.PLACING,
    SandboxStage.ACQUIRING_CAPACITY,
    SandboxStage.BOOTING,
    SandboxStage.RUNNING,
    SandboxStage.GRADING,
)

_NOT_YET_RUNNING = frozenset(
    {None, "", "QUEUED", "SCHEDULED", "SUBMITTED", "PENDING", "RUNNABLE", "STARTING"}
)


def _record_stage(record: PhaseRecord | AwsPhaseRecord) -> SandboxStage:
    """One VM's own placement journey: placing, waiting on quota, booting, or
    running. Never `GRADING` -- callers map a grader's own `RUNNING` to that."""
    if record.job_name is None:
        # frvNx: a quota wait with no Batch job is capacity acquisition, not placing.
        if record.quota_held_at is not None:
            return SandboxStage.ACQUIRING_CAPACITY
        return SandboxStage.PLACING
    if record.state in _NOT_YET_RUNNING:
        # A reservation hold (or, for on-demand, Batch's own RUNNING event)
        # marks capacity secured; only reserve-then-run sees this pre-RUNNING.
        if record.capacity_acquired_at is not None:
            return SandboxStage.BOOTING
        return SandboxStage.ACQUIRING_CAPACITY
    return SandboxStage.RUNNING


def sandbox_stage(
    environment: str, status: RunStatus, external_ref: str | None
) -> SandboxStage | None:
    """None unless the job is live; docker jobs are running the moment they are live.

    The grader phase reports `GRADING` regardless of its own VM state -- a
    plain run has no "graders: booting, waiting on quota" breakdown to show,
    so the coarse bucket is the honest answer here. `run_group_phase_stage`
    is the phase-aware sibling a run group's progress needs (428).
    """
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
    return _record_stage(handle.agent)


def run_group_phase_stage(
    environment: str, status: RunStatus, external_ref: str | None
) -> tuple[SandboxPhase, SandboxStage] | None:
    """The phase-tagged sibling of `sandbox_stage` (428): a grader VM reports
    its own placing/acquiring-capacity/booting journey instead of a blanket
    `GRADING` the moment the phase flips, so quota pacing on the grader VM --
    which competes for the same project quota as the agent VM -- is visible."""
    if status is not RunStatus.RUNNING:
        return None
    if (
        environment
        not in {RunnerEnvironment.GCPBATCH.value, RunnerEnvironment.AWSBATCH.value}
        or not external_ref
    ):
        return "agent", SandboxStage.RUNNING
    try:
        handle = (
            AwsBatchHandle.model_validate_json(external_ref)
            if environment == RunnerEnvironment.AWSBATCH.value
            else GcpBatchHandle.model_validate_json(external_ref)
        )
    except ValidationError:
        return "agent", SandboxStage.RUNNING
    if handle.phase is not BatchPhase.GRADER:
        return "agent", _record_stage(handle.agent)
    if handle.grader is None:
        # Materialising: the phase flipped before the grader record exists.
        return "grader", SandboxStage.PLACING
    stage = _record_stage(handle.grader)
    return "grader", SandboxStage.GRADING if stage is SandboxStage.RUNNING else stage


def earliest_stage(stages: list[SandboxStage | None]) -> SandboxStage | None:
    live = [stage for stage in stages if stage is not None]
    if not live:
        return None
    return min(live, key=STAGE_ORDER.index)


def earliest_phase_stage(
    entries: list[tuple[SandboxPhase, SandboxStage] | None],
) -> tuple[SandboxPhase, SandboxStage] | None:
    """`earliest_stage`'s phase-tagged sibling (428), same tie-break rule."""
    live = [entry for entry in entries if entry is not None]
    if not live:
        return None
    return min(live, key=lambda entry: STAGE_ORDER.index(entry[1]))
