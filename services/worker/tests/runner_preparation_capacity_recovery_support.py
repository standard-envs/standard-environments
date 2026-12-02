"""Preparation waits free VM capacity and preserve failure before cancellation."""

from datetime import UTC, datetime
from uuid import UUID

from ge_core.gcp_batch.handle import BatchPhase, GcpBatchHandle, PhaseRecord


def _held_handle(
    job_id: UUID,
    *,
    phase: BatchPhase = BatchPhase.GRADER,
    quota: bool = False,
    job_name: str | None = None,
    reservation: str | None = None,
    reservation_state: str | None = None,
) -> str:
    """Write the durable no-allocation phase hold produced by GCP preparation."""
    live = PhaseRecord(
        runner_preparation_held_at=datetime.now(UTC),
        quota_held_at=datetime.now(UTC) if quota else None,
        job_name=job_name,
        reservation=reservation,
        reservation_state=reservation_state,
    )
    return GcpBatchHandle(
        job_id=job_id,
        project="p",
        region="us-east1",
        bucket="b",
        phase=phase,
        agent=live
        if phase is BatchPhase.AGENT
        else PhaseRecord(job_name="old-agent", state="SUCCEEDED"),
        grader=live if phase is BatchPhase.GRADER else None,
    ).model_dump_json()
