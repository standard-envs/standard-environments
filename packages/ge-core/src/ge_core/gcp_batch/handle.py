"""The typed provider handle for a GCP Batch run.

Serialised into `RunHandle.external_ref` and into `handle.json`, so a
restarted worker rebuilds the exact same state machine from the database. A
bare string with a prefix is what rl-studio did and never dispatched on; this
is a model so every reader has to parse it.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from ge_core.gcp_batch.manifest import BatchPhase


class PhaseRecord(BaseModel):
    # Same forward tolerance as the handle: older workers ignore newer fields.
    model_config = ConfigDict(extra="ignore")

    job_name: str
    uid: str | None = None
    state: str | None = None
    created_at: datetime | None = None
    scheduled_at: datetime | None = None
    running_at: datetime | None = None
    ended_at: datetime | None = None
    output_digest: str | None = None
    #: The VM-reported run status of Harbor itself, once `done.json` exists.
    harbor_status: str | None = None
    harbor_exit_code: int | None = None
    error: str | None = None
    image_digests: dict[str, str] = Field(default_factory=dict)
    #: The VM this phase actually asked for (reserve-then-run may pick the fallback).
    machine_type: str | None = None
    #: Reserve-then-run: the one-VM reservation this phase consumes, and where.
    reservation: str | None = None
    zone: str | None = None


class GcpBatchHandle(BaseModel):
    # Newer workers add fields; an older worker must degrade, not refuse the job.
    model_config = ConfigDict(extra="ignore")

    schema_version: int = 1
    job_id: UUID
    project: str
    region: str
    bucket: str
    machine_type: str | None = None
    boot_image: str | None = None
    provisioning_model: str | None = None
    #: Fallback recreations of the *live* phase; reset when the grader starts.
    placement_attempts: int = 0
    #: Cancellation of a stalled phase requested; recreate once it is CANCELLED.
    fallback_pending: bool = False
    phase: BatchPhase = BatchPhase.AGENT
    secret_id: str | None = None
    secret_deleted: bool = False
    cancel_requested: bool = False
    agent: PhaseRecord
    grader: PhaseRecord | None = None
    #: Set once both phase trees are materialised on the worker.
    materialised: bool = False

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
    return f"ge-job-{job_id}"
