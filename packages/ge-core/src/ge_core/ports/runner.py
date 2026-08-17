"""Job execution port -- the boundary between us and Harbor.

This is the most important seam in the codebase. Harbor owns everything inside a
run: fan-out across datasets x agents x models, concurrency (`n_concurrent_trials`),
repeat attempts (`n_attempts`), retries (`max_retries`), pass@k
(`harbor.utils.pass_at_k`), and aggregation (`JobStats`). We own durability
around it: submit, queue, resume, ingest, and refusing jobs that exceed budget.

So this port is deliberately thin. It launches a Harbor job and reports status.
It must never reimplement scheduling, statistics, or scoring -- if you find
yourself computing pass@k here, the abstraction has slipped (SPEC D11, 8.7).

    LocalHarborRunner  -> `harbor run -c job.yaml --env docker`   (POC)
    GkeHarborRunner    -> `harbor run -c job.yaml --env gke`      (D12)

Both shell out to the same CLI; only the `--env` provider and credential
plumbing differ. That is the whole reason the GCP move is cheap.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

from pydantic import BaseModel, Field


class RunStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RunHandle(BaseModel):
    """Reference to an in-flight or finished Harbor job.

    `job_id` is ours (survives process death, indexes our tables).
    `external_ref` is the provider's handle, whatever that means for the
    environment in use -- a local PID file, a GKE job name.
    """

    job_id: UUID
    status: RunStatus = RunStatus.PENDING
    external_ref: str | None = None
    output_dir: Path | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    error: str | None = None


class JobSpec(BaseModel):
    """What we hand Harbor.

    `harbor_job_config` is a Harbor `JobConfig` as a plain dict -- we pass it
    through untouched rather than modelling it ourselves, so Harbor releases
    that add fields do not require changes here (SPEC 7.1 category A).
    """

    job_id: UUID
    harbor_job_config: dict[str, Any]
    environment: str = "docker"  # "docker" locally, "gke" in cloud (D12)
    submitted_by: str | None = None
    litellm_key: str | None = None  # per-run virtual key for attribution (D10)
    extra_env: dict[str, str] = Field(default_factory=dict)


@runtime_checkable
class JobRunner(Protocol):
    """Launches Harbor jobs and reports on them.

    Implementations must be resumable: `status()` and `collect()` have to work
    from a persisted RunHandle after a restart, because a lab's long job must
    outlive our deploys.
    """

    async def submit(self, spec: JobSpec) -> RunHandle: ...

    async def status(self, handle: RunHandle) -> RunHandle: ...

    async def cancel(self, handle: RunHandle) -> RunHandle: ...

    async def collect(self, handle: RunHandle) -> dict[str, Any]:
        """Return Harbor's JobResult as a dict once finished.

        Kept as a dict for the same reason as `harbor_job_config`: it is
        Harbor's model, stored verbatim in jsonb and indexed on promoted
        columns. Do not shred it here.
        """
        ...
