"""Versioned AWS state persisted before each external transition."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from ge_core.aws_batch.models import Resources
from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.ports.runner import RunStatus


class AwsPhaseRecord(BaseModel):
    """Persist a phase's allocation, launch clocks, and provider completion proof."""

    region: str
    instance_id: str
    reserved_instance_id: str | None = None
    allocation_id: UUID
    allocation_status: Literal["acquired", "refused", "unknown"] = "unknown"
    #: False for grader intent saved before any fleet acquisition is requested.
    allocation_requested: bool = True
    bucket: str
    job_name: str | None = None
    uid: str | None = None
    state: str | None = None
    secret_id: str | None = None
    secret_deleted: bool = False
    submission_intended: bool = False
    submission_name: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    staged_at: datetime | None = None
    runner_preparation_held_at: datetime | None = None
    startup_pause_seconds: float = Field(default=0, ge=0)
    scheduled_at: datetime | None = None
    running_at: datetime | None = None
    granted_at: datetime | None = None
    ended_at: datetime | None = None
    output_digest: str | None = None
    harbor_status: str | None = None
    harbor_exit_code: int | None = None
    image_digests: dict[str, str] = Field(default_factory=dict)
    error: str | None = None
    machine_type: str | None = None
    container_instance_arn: str | None = None
    drained: bool = False
    terminated: bool = False
    duplicate_job_ids: list[str] = Field(default_factory=list)

    @property
    def capacity_acquired_at(self) -> datetime | None:
        """The host grant; AWS's counterpart of GCP's reservation hold."""
        return self.granted_at

    @property
    def quota_held_at(self) -> datetime | None:
        """AWS never quota-paces (180/183 are GCP-only), so there is no hold."""
        return None


class AwsBatchHandle(BaseModel):
    schema_version: Literal[1] = 1
    provider: Literal["awsbatch"] = "awsbatch"
    job_id: UUID
    resources: Resources
    phase: BatchPhase = BatchPhase.AGENT
    agent: AwsPhaseRecord
    grader: AwsPhaseRecord | None = None
    cancel_requested: bool = False
    terminal_status: RunStatus | None = None
    failure_stage: str | None = None
    failure_reason: str | None = None
    failure_retryable: bool = False
    error: str | None = None
    materialised: bool = False
    staged: bool = False
    #: 229a: cleanup already proved inactive; the sweep skips it forever after.
    reconcile_settled: bool = False

    def live(self) -> AwsPhaseRecord:
        if self.phase is BatchPhase.GRADER:
            if self.grader is None:
                raise ValueError("grader phase has no allocation")
            return self.grader
        return self.agent
