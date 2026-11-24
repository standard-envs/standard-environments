"""What a running job is actually doing, read from the runner's durable handle."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import ValidationError

from ge_core.config import RunnerEnvironment
from ge_core.gcp_batch.client import (
    CANCELLATION_IN_PROGRESS,
    CANCELLED,
    DELETION_IN_PROGRESS,
)
from ge_core.gcp_batch.handle import BatchPhase, GcpBatchHandle, PhaseRecord
from ge_core.ports.runner import RunStatus


class SandboxStage(StrEnum):
    #: 427: submit deferred this job's registry liveness probe to the worker.
    CHECKING_IMAGES = "checking_images"
    #: 422: this job is held on the dataset image publish it started.
    PUBLISHING = "publishing"
    PREPARING_RUNNER = "preparing_runner"
    PLACING = "placing"
    #: Waiting on quota or a reservation; no VM secured yet (183).
    ACQUIRING_CAPACITY = "acquiring_capacity"
    #: A VM is secured and Batch is booting it; the container has not started.
    BOOTING = "booting"
    RUNNING = "running"
    GRADING = "grading"


#: Which VM a stage was observed on (428); run-group progress splits by it.
SandboxPhase = Literal["agent", "grader"]

#: Earliest first: a task with several live jobs reports the least advanced one.
STAGE_ORDER = (
    SandboxStage.CHECKING_IMAGES,
    SandboxStage.PUBLISHING,
    SandboxStage.PREPARING_RUNNER,
    SandboxStage.PLACING,
    SandboxStage.ACQUIRING_CAPACITY,
    SandboxStage.BOOTING,
    SandboxStage.RUNNING,
    SandboxStage.GRADING,
)

_NOT_YET_RUNNING = frozenset(
    {None, "", "QUEUED", "SCHEDULED", "SUBMITTED", "PENDING", "RUNNABLE", "STARTING"}
)


def _record_stage(record: PhaseRecord) -> SandboxStage:
    """One VM's own placement journey: placing, waiting on quota, booting, or
    running. Never `GRADING` -- callers map a grader's own `RUNNING` to that."""
    if record.job_name is None:
        # Reserve-then-run holds a VM before the Batch job exists (Codex, PR 435).
        if record.capacity_acquired_at is not None:
            return SandboxStage.BOOTING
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


def _hold_stage(
    status: RunStatus,
    preflight_pending: bool,
    publish_pending: bool,
    runner_pending: bool,
) -> SandboxStage | None:
    """A submit pre-flight hold's stage (427, 422). A claim commits RUNNING
    before either check runs, so a hold applies to a claimed job too."""
    if status not in (RunStatus.PENDING, RunStatus.RUNNING):
        return None
    if runner_pending:
        return SandboxStage.PREPARING_RUNNER
    if preflight_pending:
        return SandboxStage.CHECKING_IMAGES
    if publish_pending:
        return SandboxStage.PUBLISHING
    return None


def sandbox_stage(
    environment: str,
    status: RunStatus,
    external_ref: str | None,
    *,
    preflight_pending: bool = False,
    publish_pending: bool = False,
    runner_pending: bool = False,
) -> SandboxStage | None:
    """None unless the job is live or held on a submit pre-flight stage (427,
    422); `run_group_phase_stage` is the phase-aware sibling (428)."""
    held = _hold_stage(status, preflight_pending, publish_pending, runner_pending)
    if held is not None:
        return held
    if status is not RunStatus.RUNNING:
        return None
    if environment != RunnerEnvironment.GCPBATCH.value or not external_ref:
        return SandboxStage.RUNNING
    try:
        handle = GcpBatchHandle.model_validate_json(external_ref)
    except ValidationError:
        return SandboxStage.RUNNING
    if handle.phase is BatchPhase.GRADER:
        return SandboxStage.GRADING
    return _record_stage(handle.agent)


def run_group_phase_stage(
    environment: str,
    status: RunStatus,
    external_ref: str | None,
    *,
    preflight_pending: bool = False,
    publish_pending: bool = False,
    runner_pending: bool = False,
) -> tuple[SandboxPhase, SandboxStage] | None:
    """`sandbox_stage` tagged by VM (428): a grader reports its own placement
    journey, so grader quota pacing is visible, and `GRADING` once it runs."""
    held = _hold_stage(status, preflight_pending, publish_pending, runner_pending)
    if held is not None and (not runner_pending or status is RunStatus.PENDING):
        return "agent", held
    if status is not RunStatus.RUNNING:
        return None
    if environment != RunnerEnvironment.GCPBATCH.value or not external_ref:
        return "agent", held or SandboxStage.RUNNING
    try:
        handle = GcpBatchHandle.model_validate_json(external_ref)
    except ValidationError:
        return "agent", held or SandboxStage.RUNNING
    if held is not None:
        return "grader" if handle.phase is BatchPhase.GRADER else "agent", held
    if handle.phase is not BatchPhase.GRADER:
        return "agent", _record_stage(handle.agent)
    if handle.grader is None:
        # Materialising: the phase flipped before the grader record exists.
        return "grader", SandboxStage.PLACING
    stage = _record_stage(handle.grader)
    return "grader", SandboxStage.GRADING if stage is SandboxStage.RUNNING else stage


#: Batch states that stopped or are stopping a phase: no container of it runs, and a
#: stalled placement's cancellation is followed by another placement.
_HALTING_STATES = frozenset({CANCELLATION_IN_PROGRESS, DELETION_IN_PROGRESS, CANCELLED})


def _agent_stopped(handle: GcpBatchHandle) -> bool:
    """Whether the handle's agent phase is stopped or stopping; a grader phase means it
    finished, and Batch's placement retry takes an agent only from a stopped one."""
    if handle.phase is not BatchPhase.AGENT or handle.agent is None:
        return False
    return (handle.agent.state or "") in _HALTING_STATES


def job_started(environment: str, status: RunStatus, external_ref: str | None) -> bool:
    """Its agent container runs, or it has moved on to grading; a Batch trial still
    placing, waiting on quota or booting its agent VM has not, nor a stopped agent."""
    if external_ref is None:
        return False
    if environment == RunnerEnvironment.GCPBATCH.value:
        try:
            handle = GcpBatchHandle.model_validate_json(external_ref)
        except ValidationError:
            handle = None
        if handle is not None and _agent_stopped(handle):
            return False
    placed = run_group_phase_stage(environment, status, external_ref)
    if placed is None:
        return False
    phase, stage = placed
    return phase == "grader" or stage is SandboxStage.RUNNING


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
