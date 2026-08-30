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

from pydantic import BaseModel, Field, field_validator

from ge_core.models.credential import CredentialMaterial
from ge_core.models.market import CredentialSource
from ge_core.ports.model_gateway import ModelRoute


class RunStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RuntimeState(StrEnum):
    """Whether a durable runner can prove its external runtime is stopped."""

    ACTIVE = "active"
    INACTIVE = "inactive"
    UNKNOWN = "unknown"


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
    #: Provider selection carried per job (121): `{project_id, region,
    #: machine_type?}` for `gcpbatch`; empty for the local docker lane.
    environment_kwargs: dict[str, Any] = Field(default_factory=dict)
    submitted_by: str | None = None
    litellm_key: str | None = None  # per-run virtual key for attribution (D10)
    #: Ephemeral, route-manager-produced provider channels. Never persisted in
    #: Postgres; remote runners carry it only in their private secret payload.
    gateway_env: dict[str, str] = Field(default_factory=dict, repr=False)
    #: The reviewed per-job selectors (persisted as `job_env`). The API and
    #: runner accept only exact name/value pairs from the shared registry;
    #: credentials have dedicated platform/vault layers.
    extra_env: dict[str, str] = Field(default_factory=dict)
    #: The submitter's BYO credential for the agent phase (SPEC 5.3c,
    #: R14/R24). The runner delivers it through Harbor's agent-only channel;
    #: it must never be ambient where a contributed verifier can interpolate
    #: it. `None` means no agent credential was supplied; only a real
    #: `litellm_key` identifies a platform-funded run.
    #:
    #: **This is where the precedence rule is written down.** `extra_env` and
    #: `litellm_key` were the only inputs before, and `_child_env` overwrote
    #: `OPENAI_API_KEY` from the virtual key unconditionally -- so composing a
    #: BYO credential into `extra_env` would have produced a run that
    #: authenticates with one credential and is billed to another, depending on
    #: dictionary order. A separate field makes the order explicit: platform
    #: key first, credential last, credential's `unset` list last of all.
    credential: CredentialMaterial | None = None
    #: The independently selected verifier/judge credential. Keeping the roles
    #: separate on the port is the security boundary: a judge credential is
    #: delivered through Harbor's verifier-only channel, and an agent token is
    #: never available to the verifier container.
    judge_credential: CredentialMaterial | None = None
    #: Immutable normalized model authority loaded from the admitted route rows.
    #: Provider secrets remain in ``credential``; this carries only exact typed
    #: endpoint/model/price materialization instructions.
    model_route: ModelRoute | None = None

    @field_validator("gateway_env")
    @classmethod
    def gateway_env_is_the_exact_runtime_contract(
        cls, value: dict[str, str]
    ) -> dict[str, str]:
        expected = {
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_BASE_URL",
            "LITELLM_KEY",
            "OPENAI_API_KEY",
            "OPENAI_BASE_URL",
        }
        if value and (set(value) != expected or not all(value.values())):
            raise ValueError(
                "gateway environment must match the exact runtime contract"
            )
        return value

    @property
    def credential_source(self) -> CredentialSource:
        """Which tier this run is metered under (013's column, D14).

        Derived rather than stored so the recorded provenance cannot disagree
        with what was actually injected -- ingest writes what this says, and a
        second field somebody sets by hand is a second thing to get wrong.
        `unknown` when there is no credential *and* no virtual key: an
        unattributable run is ineligible for delivery, which is the safe
        direction to be wrong in.
        """
        if self.credential is not None:
            return self.credential.source
        if self.judge_credential is not None:
            return self.judge_credential.source
        return (
            CredentialSource.PLATFORM
            if self.gateway_env or self.litellm_key
            else CredentialSource.UNKNOWN
        )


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
