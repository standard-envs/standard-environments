"""The typed provider handle for a GCP Batch run.

Serialised into `RunHandle.external_ref` and into `handle.json`, so a
restarted worker rebuilds the exact same state machine from the database. A
bare string with a prefix is what rl-studio did and never dispatched on; this
is a model so every reader has to parse it.
"""

from __future__ import annotations

import re
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ge_core.gcp_batch.client import TERMINAL_STATES
from ge_core.gcp_batch.manifest import BatchPhase, CasLocation, ContainerLimits
from ge_core.gcp_batch.usage import PhaseUsage
from ge_core.ports.runner import TeamExecutionDescriptor

#: Schemas 4-6 add preparation holds, VM-slot ownership and graded_in_place.
#: Schemas 7-9 guard quota cancellation, Pause and pending grader stops.
HANDLE_SCHEMA_VERSION = 9
#: Older workers ignore unknown fields, so only hosted teams need a newer reader.
TEAM_HANDLE_SCHEMA_VERSION = 10
TEAM_REGRADE_SCHEMA_VERSION = 11

#: A v1 handle counted attempts only in the job name's `-rN` suffix.
_JOB_ATTEMPT = re.compile(r"-r(\d+)$")


class AdvanceTarget(BaseModel):
    """The candidate a phase moves to next; persisted before its hold is released."""

    model_config = ConfigDict(extra="ignore")

    candidate_index: int
    region: str
    zone: str | None = None
    machine_type: str
    #: Same candidate again with `goog-batch-skip-quota-check` (KTD10).
    skip_quota_check: bool = False
    #: Release the queued attempt's hold and place its replacement with a fresh one.
    release_for_quota: bool = False
    #: Original wait start, kept off the live phase once Batch reports RUNNING.
    quota_held_before_running: datetime | None = None
    #: Hold acquisition time, persisted before the external create so a
    #: crash-recovery adopt reuses it (fobSz).
    capacity_acquired_at: datetime | None = None


class TerminalFailure(BaseModel):
    """The settled failure of a handle, so every later poll re-reports it verbatim."""

    model_config = ConfigDict(extra="ignore")

    stage: str
    reason: str
    retryable: bool
    error: str | None = None


class PreemptedSliceRecord(BaseModel):
    """Persisted timestamps for one Spot execution ended by exit 50001."""

    model_config = ConfigDict(extra="ignore")

    running_at: datetime | None = None
    ended_at: datetime | None = None


class PhaseRecord(BaseModel):
    """Persisted phase execution and placement state within the handle schema."""

    model_config = ConfigDict(extra="ignore")

    #: None while the phase is Deciding: a handle exists before a Batch job does.
    job_name: str | None = None
    uid: str | None = None
    state: str | None = None
    created_at: datetime | None = None
    scheduled_at: datetime | None = None
    running_at: datetime | None = None
    #: When Google began billing the VM, its boot included. Usage is metered from it;
    #: placement goes by `running_at`. None when Google did not say.
    machine_started_at: datetime | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    #: Earlier Spot executions ended by exit 50001 before the phase's final run.
    preempted_slices: list[PreemptedSliceRecord] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )
    #: True when the phase's final execution ended by Spot exit 50001.
    preempted: bool = Field(default=False, exclude_if=lambda value: not value)
    #: Final execution's RUNNING time, set only when prior slices were preempted.
    final_running_at: datetime | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    #: Guards against re-reading task events once a terminal Spot phase was checked.
    preemption_checked: bool = Field(default=False, exclude_if=lambda value: not value)
    #: A VM was secured (reservation held, or Batch's own RUNNING as the
    #: fallback signal) — distinct from `running_at`'s container boot (183).
    capacity_acquired_at: datetime | None = None
    ended_at: datetime | None = None
    output_digest: str | None = None
    #: The VM-reported run status of Harbor itself, once `done.json` exists.
    harbor_status: str | None = None
    harbor_exit_code: int | None = None
    #: Batch status events this phase's last evaluation saw; a newer one wakes it.
    events_seen: int = 0
    error: str | None = None
    image_digests: dict[str, str] = Field(default_factory=dict)
    #: The Harbor commit the VM ran, copied from `done.json`.
    harbor_commit: str | None = None
    #: The VM this phase actually asked for (reserve-then-run may pick the fallback).
    machine_type: str | None = None
    #: What the phase used, from the VM's usage.json read with its done.json.
    usage: PhaseUsage | None = None
    #: Reserve-then-run: the one-VM reservation this phase consumes, and where.
    reservation: str | None = None
    zone: str | None = None
    #: Where this attempt was placed: the Batch location and declared candidate.
    region: str | None = None
    candidate_index: int | None = None
    attempt: int = 0
    #: `held` | `consumed` | `released` (R8); None when no reservation was made.
    reservation_state: str | None = None
    capacity_wait_started_at: datetime | None = None
    #: This attempt was created with the skip-quota-check label (KTD10).
    skip_quota_check: bool = False
    #: Held by the project's own quota since; queueing, not absent capacity.
    quota_held_at: datetime | None = None
    #: Runner preparation uses its own deadline, outside the placement budget.
    runner_preparation_held_at: datetime | None = None
    #: Worker admission durably reacquired the VM slot for this idle phase.
    runner_preparation_slot_acquired_at: datetime | None = None


class GcpBatchHandle(BaseModel):
    """Persisted job state interpreted only after its schema version is accepted."""

    model_config = ConfigDict(extra="ignore", hide_input_in_errors=True)

    schema_version: int = Field(default=HANDLE_SCHEMA_VERSION, strict=True, ge=1)
    team_regrade_id: UUID | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    team_execution: TeamExecutionDescriptor | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    job_id: UUID
    project: str
    region: str
    bucket: str
    #: The submitter each phase is launched for (`BatchJobRequest.user_id`);
    #: None on a handle saved before #1796.
    # Review finding shown invalid: a manifest fallback would read GCS on every launch
    # of a job with no submitter, to label jobs already in flight at one deploy.
    submitted_by: str | None = None
    #: Billing organization UUID (`BatchJobRequest.organization_id`); None if older.
    organization_id: str | None = None
    machine_type: str | None = None
    #: The job named a machine type; otherwise each candidate's own order is tried.
    machine_type_requested: bool = False
    #: Sized from the task or named as its floor, so fallbacks and group shapes fit it.
    machine_type_derived: bool = False
    #: The grader's own type when it differs from `machine_type`, sized like it.
    # Review note (PR 1374): no schema bump, as for `run_seconds` (2026-10-29): only a
    # rolled-back worker reads this handle older (the control lease allows one), and a
    # newer schema would refuse every in-flight job; that worker grades on machine_type.
    grader_machine_type: str | None = None
    #: Limits below the declaration that the grader's Batch job env sets, or None.
    grader_limits: ContainerLimits | None = None
    boot_image: str | None = None
    #: Per-job boot disk (GB); None reads the settings default (pre-415 handles).
    boot_disk_gb: int | None = None
    #: The grader's disk when the agent tree it stores needs more than `boot_disk_gb`.
    # No schema bump: a rolled-back worker ignores it and grades on `boot_disk_gb`.
    grader_boot_disk_gb: int | None = None
    provisioning_model: str | None = None
    #: Phase -> `maxRunDuration` from the task's declared clocks; absent: the default.
    # No schema bump: a rolled-back worker then runs the grader at the fixed default
    # every job had before this field, where a newer schema would refuse every
    # in-flight job, those the default fits included (review, 2026-10-29).
    run_seconds: dict[str, int] = Field(default_factory=dict)
    #: Phase -> the GPU shapes it may place on, preferred first; absent: a CPU phase.
    gpu_shapes: dict[str, list[str]] = Field(default_factory=dict)
    phase: BatchPhase = BatchPhase.AGENT
    secret_id: str | None = None
    #: Held worker-only secret for the grader's judge login during the agent phase,
    #: promoted onto `secret_id` and deleted at `_advance_to_grader` (cleared to None
    #: on the GRADER handle); None when both phases share `secret_id` from launch.
    # No schema bump: after promotion a rolled-back worker reads `secret_id` (v2) and
    # deletes it normally. Before promotion, drain in-flight separated `start.sh` agent
    # phases before rolling back to a pre-split worker (same drain rule as ADR-0036);
    # any un-swept `-grader` secret remains worker-only until a newer worker reconciles.
    grader_secret_id: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    #: The dedicated VM account chosen at submission, if this job is a canary.
    # ADR-0036 drains canaries before rollback to workers that ignore this field.
    runner_service_account: str | None = None
    secret_deleted: bool = False
    cancel_requested: bool = False
    #: The exact grader job selected for ordinary group cancellation.
    grader_cancel_job_name: str | None = None
    grader_cancel_requested_at: datetime | None = None
    grader_cancel_sent: bool = False
    #: Pause cancel intent. Suspend placement clocks until Batch settles it.
    pause_cancel_requested_at: datetime | None = None
    #: The clock stop for a confirmed park, with no allocation or placement deadline.
    user_paused_at: datetime | None = None
    #: The group pause seen by the last placement decision.
    observed_group_pause_at: datetime | None = None
    #: v1 only: a stalled phase whose cancel is in flight, to be recreated on the
    #: fallback machine type. Consumed by the upgrade the runner completes.
    fallback_pending: bool = False
    agent: PhaseRecord
    grader: PhaseRecord | None = None
    #: U9: where this job's phase trees are (the shared CAS); None for a job begun
    #: before it, whose trees were copied into the shared CAS (`tree_location`).
    trees: CasLocation | None = None
    #: Set once both phase trees are materialised on the worker.
    materialised: bool = False
    #: The next candidate, written before the current hold is released (KTD13).
    advance_pending: AdvanceTarget | None = None
    #: First reserve attempt of the live phase: the hard budget's clock (KTD5).
    placement_started_at: datetime | None = None
    #: Budget spent while a job was live: cancel first, terminalize once Batch agrees.
    budget_expired: bool = False
    #: `RunStatus` value once settled; a settled Deciding handle is never re-placed.
    terminal_status: str | None = None
    #: Additive in v2: how it settled, so a re-poll rebuilds the same `RunHandle`.
    terminal_failure: TerminalFailure | None = None
    #: 182: for a grading-only regrade, the id whose CAS directory layout
    #: `agent.output_digest` actually uses -- never this job's own id.
    regrade_source_job_id: UUID | None = None
    #: The task cannot be regraded, so the agent phase grades in place and is the
    #: job's only phase; older handles read False.
    graded_in_place: bool = False
    #: Whether the agent phase settled the job without a grader phase: it recorded no
    #: agent output, or every gradable trial lost its artifact copy.
    # Review finding shown invalid: a worker predating `settled_at_agent` drops it
    # and runs today's transition; bumping schema makes it refuse new handles and
    # strand running jobs across a rollout.
    settled_at_agent: bool = False

    @property
    def agent_only(self) -> bool:
        """The agent phase is the job's only one: it graded in place, or it settled
        the job (no agent output, or every gradable copy lost), placing no grader VM."""
        return self.graded_in_place or self.settled_at_agent

    @property
    def operator_id(self) -> UUID | None:
        """One installation owns either the original trial or its later regrade."""
        return (
            self.team_execution.contract_id
            if self.team_execution
            else self.team_regrade_id
        )

    @model_validator(mode="after")
    def upgrade_older_versions(self) -> GcpBatchHandle:
        """Upgrade v1 placement and attempts; keep records from later schemas."""
        if (
            self.team_regrade_id is not None
            or self.schema_version == TEAM_REGRADE_SCHEMA_VERSION
        ):
            if (
                self.schema_version != TEAM_REGRADE_SCHEMA_VERSION
                or self.team_regrade_id is None
                or self.team_execution is not None
                or self.phase is not BatchPhase.GRADER
                or self.grader is None
                or self.regrade_source_job_id is None
                or self.graded_in_place
            ):
                raise ValueError("expected a verifier-only hosted team handle")
            return self
        if self.team_execution is not None:
            if (
                self.schema_version != TEAM_HANDLE_SCHEMA_VERSION
                or self.phase is not BatchPhase.AGENT
                or not self.graded_in_place
                or self.grader is not None
                or self.regrade_source_job_id is not None
            ):
                raise ValueError("expected an in-place hosted team handle")
            return self
        if self.schema_version == TEAM_HANDLE_SCHEMA_VERSION:
            raise ValueError("missing team descriptor")
        if self.schema_version >= HANDLE_SCHEMA_VERSION:
            return self
        if self.schema_version >= 2:
            self.schema_version = HANDLE_SCHEMA_VERSION
            return self
        for record in (self.agent, self.grader):
            if record is None:
                continue
            if record.region is None:
                record.region = self.region
            if record.job_name is not None:
                found = _JOB_ATTEMPT.search(record.job_name)
                record.attempt = int(found.group(1)) if found else 0
        live = self.live()
        if (
            self.placement_started_at is None
            and live.job_name is not None
            and live.ended_at is None
            and live.state not in TERMINAL_STATES
        ):
            # v1 kept no placement clock; the live phase's own timing is the start.
            self.placement_started_at = live.created_at or live.scheduled_at
        self.schema_version = HANDLE_SCHEMA_VERSION
        return self

    def grading_phase(self) -> BatchPhase:
        """The phase whose tree is the job's result: the grader's, or the agent's when
        that phase is the job's only one, as a settled-at-agent job places no grader."""
        return BatchPhase.AGENT if self.agent_only else BatchPhase.GRADER

    def live(self) -> PhaseRecord:
        return (
            self.grader
            if self.phase is BatchPhase.GRADER and self.grader
            else self.agent
        )

    @staticmethod
    def job_name(project: str, region: str, job_id: UUID, phase: BatchPhase) -> str:
        return (
            f"projects/{project}/locations/{region}/jobs/{batch_job_id(job_id, phase)}"
        )


def batch_job_id(job_id: UUID, phase: BatchPhase, attempt: int = 0) -> str:
    """`ge-<uuid>-<phase>[-rN]`: within Batch's 63-char id limit."""
    suffix = f"-r{attempt}" if attempt else ""
    return f"ge-{job_id}-{phase.value}{suffix}"


def secret_id_for(job_id: UUID) -> str:
    """The secret a job's phases read; the IAM grant and the sweep go by its prefix."""
    return f"ge-job-{job_id}"


def grader_secret_id_for(job_id: UUID) -> str:
    """The secret of a grader whose judge's login the agent phase must not hold."""
    return f"{secret_id_for(job_id)}-grader"


def tree_location(trees: CasLocation | None, *, cas: CasLocation | None) -> CasLocation:
    """Where a job's phase trees are: its recorded `trees`, else (a job begun before
    U9, whose trees were copied in) the shared CAS; ValueError when neither is known."""
    if trees is not None:
        return trees
    if cas is not None:
        return cas
    raise ValueError("job records no tree store and no shared CAS is configured")
