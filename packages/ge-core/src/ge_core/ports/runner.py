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

import re
from collections.abc import Awaitable, Callable
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Literal,
    NamedTuple,
    Protocol,
    Self,
    runtime_checkable,
)
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StrictBool,
    field_validator,
    model_serializer,
    model_validator,
)

from ge_cli_core.team import TEAM_HARNESS
from ge_core.models.common import Digest
from ge_core.models.credential import CredentialMaterial
from ge_core.models.market import CredentialSource
from ge_core.ports.gateway_route import GatewayRuntime
from ge_core.ports.model_gateway import ModelRoute

if TYPE_CHECKING:
    from ge_core.task_tree import ManifestPath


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
    #: A VM was secured, distinct from `started_at`'s container boot (183):
    #: "acquiring capacity" runs until this, then "booting" until `started_at`.
    capacity_acquired_at: datetime | None = None
    finished_at: datetime | None = None
    error: str | None = None
    #: A runner-classified terminal failure (164 KTD11); None defers to the worker.
    failure_stage: str | None = None
    failure_reason: str | None = None
    failure_retryable: bool | None = None
    #: 182: a durable, cross-worker digest for evidence this job already
    #: produced (e.g. a completed agent phase), so a retry can regrade it
    #: instead of re-running. None when the runner retains nothing reusable.
    retained_output_ref: str | None = None
    #: Group request that stopped a grader. Set only on the cancelled outcome.
    group_cancelled_at: datetime | None = None
    #: A running job's next look with no event (a deadline or a stall timeout);
    #: None while only a provider event can move it.
    next_look_at: datetime | None = None
    #: Running but holding no provider job: it waits for capacity or a runner image.
    placement_held: bool = False
    #: Confirmed paused with no provider job or reservation.
    parked_for_pause: bool = False
    #: The local launch's intent nonce, so recovery retires only that launch's intent;
    #: None for other runners and for handles written before it was recorded.
    launch_nonce: str | None = None
    #: The local supervisor's kernel start identity, beside its pid in `external_ref`;
    #: None for other runners and for handles written before it was recorded.
    supervisor_start_identity: str | None = None


_Amount = Annotated[int, Field(strict=True, ge=0)]


class TeamResourceRequest(BaseModel):
    """One operator service or retained dataset, per replica in a concurrent set."""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    cpus: _Amount = 0
    memory_mib: _Amount = 0
    storage_mib: _Amount = 0
    replicas: int = Field(default=1, strict=True, gt=0)


class TeamResources(BaseModel):
    """Additional operator requests live in each phase of one hosted attempt."""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    setup: tuple[TeamResourceRequest, ...] = ()
    play: tuple[TeamResourceRequest, ...] = ()
    seal: tuple[TeamResourceRequest, ...] = ()
    verification: tuple[TeamResourceRequest, ...] = ()
    cleanup: tuple[TeamResourceRequest, ...] = ()
    verifier_overlap: StrictBool = False
    setup_sec: _Amount = 0
    seal_sec: _Amount = 0


class TeamRegrade(BaseModel):
    """Verifier-only approval for a selected version without a participant roster."""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    contract_id: UUID
    task_digest: Digest


class TeamExecutionIdentity(BaseModel):
    """Public references to one approved operator revision and frozen target."""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    schema_version: Literal[1]
    harness: str
    contract_id: UUID
    task_digest: Digest
    package_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    lineup_digest: Digest
    resources: TeamResources | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @field_validator("schema_version", mode="before")
    @classmethod
    def _integer_version(cls, value: object) -> int:
        """Keep booleans and floats from matching an integer literal."""
        if type(value) is not int:
            raise ValueError("expected an integer schema version")
        return value

    @field_validator("harness")
    @classmethod
    def _team_harness(cls, value: str) -> str:
        """Reserve this contract for the registered team harness."""
        if value != TEAM_HARNESS:
            raise ValueError("expected the team harness")
        return value


class TeamExecutionDescriptor(TeamExecutionIdentity):
    """A runner can identify the target without carrying commands or credentials."""

    contract_digest: Digest
    seat_count: int = Field(strict=True, gt=0)


_Rate = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]


class TeamSeatPricing(BaseModel):
    """Snapshot the gateway's USD rates per million tokens."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    input: _Rate
    output: _Rate
    cache_read: _Rate | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    cache_write: _Rate | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class TeamSeatBinding(BaseModel):
    """Transport metadata for a seat whose key stays in its private grant."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    protocol: Literal["messages", "responses", "chat_completions", "openai", "gemini"]
    allowed_model: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:/-]*$")
    served_model: str
    channel_kind: Literal["direct", "proxy", "byok"]
    upstream_base: str
    auth_mode: Literal["provider", "bearer"]
    model_pricing: TeamSeatPricing | None = None

    @staticmethod
    def direct_auth(protocol: str) -> Literal["provider", "bearer"]:
        """Native Messages and Gemini clients use their provider's key header."""
        return "provider" if protocol in ("messages", "gemini") else "bearer"

    @model_validator(mode="after")
    def _transport(self) -> Self:
        """Keep the endpoint free of credentials and protocol-specific suffixes."""
        base = self.upstream_base
        url = urlsplit(base)
        direct = self.channel_kind == "direct"
        byok = self.channel_kind == "byok"
        proxy = self.channel_kind == "proxy"
        if (
            base != f"https://{url.netloc}{url.path}"
            or not re.fullmatch(r"[a-zA-Z0-9.-]+(?::[0-9]+)?", url.netloc)
            or not url.hostname
            or url.port == 0
            or ".." in base
            or self.auth_mode
            != (self.direct_auth(self.protocol) if direct else "bearer")
            or ".." in self.allowed_model
            or self.allowed_model.startswith("ge-seat-")
            or (self.protocol == "gemini" and (byok or ":" in self.allowed_model))
            or ("/" in self.allowed_model and (proxy or self.protocol == "gemini"))
            or (not byok and self.served_model != self.allowed_model)
        ):
            raise ValueError("invalid seat transport")
        if proxy:
            prefix, _, identifier = url.path.rpartition("/")
            if prefix != "/api/cli-proxy" or str(UUID(identifier)) != identifier:
                raise ValueError("invalid seat relay")
        elif url.path and (byok or re.search(r"/(v\d[^/]*)?$", url.path)):
            raise ValueError("expected a seat upstream origin")
        return self


class TeamSeatRun(BaseModel):
    """One seat as an ordinary run's agent entry, for Harbor's own agent class. Its
    `{key}` and `{base_url}` are filled where the seat's grant is read."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    name: str
    model_name: str
    kwargs: dict[str, Any]
    env: dict[str, str]
    #: Hosts the seat itself calls; the hub's upstream is not one of them.
    extra_allowed_hosts: tuple[str, ...]
    #: Hosts its install calls, by Harbor's installer or by a plugin's install line.
    setup_hosts: tuple[str, ...]


class TeamSeatPayload(BaseModel):
    """One private model grant for a single participant."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    credential: CredentialMaterial | None = Field(default=None, repr=False)
    gateway_runtime: GatewayRuntime | None = Field(default=None, repr=False)
    binding: TeamSeatBinding | None = Field(
        default=None, repr=False, exclude_if=lambda value: value is None
    )
    run: TeamSeatRun | None = Field(
        default=None, repr=False, exclude_if=lambda value: value is None
    )
    #: The launch chose this agent's CLI in place of the task's own command.
    picked: bool = Field(default=False, exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def _one_grant(self) -> Self:
        """A scripted member has no entry, and a model seat has one grant."""
        if (self.credential is None) == (self.gateway_runtime is None):
            raise ValueError("expected one seat grant")
        if self.credential is not None and not self.credential.env:
            raise ValueError("empty seat credential")
        binding = self.binding
        if binding is None:
            return self
        if self.gateway_runtime is not None:
            if (
                binding.channel_kind != "byok"
                or binding.upstream_base != self.gateway_runtime.base_url
            ):
                raise ValueError("seat gateway does not match its binding")
        else:
            assert self.credential is not None
            proxy = binding.channel_kind == "proxy"
            if (
                binding.channel_kind == "byok"
                or self.credential.source is not CredentialSource.BYO_API_KEY
                or self.credential.proxy_url
                != (binding.upstream_base if proxy else None)
                or (proxy and self.credential.proxy_key_env not in self.credential.env)
            ):
                raise ValueError("seat credential does not match its binding")
        return self


class TeamRolePayload(BaseModel):
    """Bind seat grants to one attempt independently of the judge channels: to an
    operator's contract, or to the roster of a team that runs as an ordinary task."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    schema_version: int = Field(strict=True, ge=1, le=1)
    job_id: UUID
    contract_digest: Digest | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    #: The launch's team in the form of task.toml's `[metadata.team]`.
    roster: dict[str, Any] | None = Field(
        default=None, repr=False, exclude_if=lambda value: value is None
    )
    seats: dict[Annotated[str, Field(min_length=1)], TeamSeatPayload] = Field(
        repr=False
    )

    @model_validator(mode="after")
    def _one_team(self) -> Self:
        """A roster names every agent that has a grant, and each has its entry."""
        if (self.contract_digest is None) == (self.roster is None):
            raise ValueError("expected one team contract or roster")
        if self.roster is None:
            return self
        members = {member["name"] for member in self.roster["members"]}
        if self.seats.keys() - members:
            raise ValueError("a seat grant names no team member")
        if any(seat.run is None for seat in self.seats.values()):
            raise ValueError("a team seat needs its agent entry")
        return self


class JobSpec(BaseModel):
    """What we hand Harbor.

    `harbor_job_config` is a Harbor `JobConfig` as a plain dict -- we pass it
    through untouched rather than modelling it ourselves, so Harbor releases
    that add fields do not require changes here (SPEC 7.1 category A).
    """

    model_config = ConfigDict(hide_input_in_errors=True)

    job_id: UUID
    harbor_job_config: dict[str, Any]
    environment: str = "docker"  # "docker" locally, "gke" in cloud (D12)
    #: Provider selection carried per job (121): `{project_id, region,
    #: machine_type?}` for `gcpbatch`; empty for the local docker lane.
    environment_kwargs: dict[str, Any] = Field(default_factory=dict)
    submitted_by: str | None = None
    #: Billing organization UUID (`BatchJobRequest.organization_id`), or None.
    organization_id: str | None = None
    litellm_key: str | None = Field(default=None, repr=False)
    #: Ephemeral, route-manager-produced provider channels. Never persisted in
    #: Postgres; remote runners carry it only in their private secret payload.
    gateway_runtime: GatewayRuntime | None = Field(default=None, repr=False)
    #: The grader's own gateway key, when its judge spends a saved API key.
    judge_gateway_runtime: GatewayRuntime | None = Field(default=None, repr=False)
    gateway_credential_source: CredentialSource | None = None
    #: Proven agent funding for a package launcher, independent of its judge.
    package_credential_source: CredentialSource | None = Field(
        default=None, exclude=True
    )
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
    #: Saved task secrets by host variable (`TASK_SECRETS`), resolved at launch for
    #: the variables this job's tasks declare; delivered only into declaring sections.
    task_secrets: dict[str, str] = Field(default_factory=dict, repr=False)

    #: Seat credentials cross the wire only through the private Batch payload.
    team_contract: bytes | None = Field(default=None, repr=False, exclude=True)
    team_roles: TeamRolePayload | None = Field(default=None, repr=False, exclude=True)
    team_execution: TeamExecutionDescriptor | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    # A regrade has no descriptor or seats, but its judge still belongs to the team.
    team_regrade: bool = Field(default=False, repr=False, exclude=True)

    @property
    def plain_team(self) -> TeamRolePayload | None:
        """The agents of a team that runs as one ordinary task, with no operator."""
        roles = self.team_roles
        return roles if roles is not None and roles.roster is not None else None

    @model_serializer(mode="wrap")
    def _public_job(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """Keep a hosted job's private channels in the phase secret alone."""
        data: dict[str, Any] = handler(self)
        if (
            self.team_execution is not None
            or self.team_roles is not None
            or self.team_regrade
        ):
            for name in (
                "judge_credential",
                "judge_gateway_runtime",
                "task_secrets",
                "credential",
                "gateway_runtime",
                "litellm_key",
            ):
                data.pop(name, None)
        return data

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
        package_source = self.package_credential_source
        if (
            package_source is not None
            and package_source is not CredentialSource.UNKNOWN
        ):
            return package_source
        if self.team_roles is not None and self.team_roles.seats:
            # One tier per job. R24 puts sign-ins first, then a saved API key or proxy;
            # the caller names the owner's keys only when they pay for every model seat.
            if any(
                seat.credential is not None
                and seat.credential.source is CredentialSource.BYO_OAUTH
                for seat in self.team_roles.seats.values()
            ):
                return CredentialSource.BYO_OAUTH
            return self.gateway_credential_source or CredentialSource.BYO_API_KEY
        if self.credential is not None:
            return self.credential.source
        if self.gateway_credential_source is not None:
            return self.gateway_credential_source
        if self.gateway_runtime or self.litellm_key:
            return CredentialSource.OWNER_KEYS
        if self.judge_credential is not None:
            return self.judge_credential.source
        if self.judge_gateway_runtime is not None:
            return CredentialSource.BYO_API_KEY
        return CredentialSource.UNKNOWN


class SettledPlacement(NamedTuple):
    """Where a shared placement decision sits: the candidate and its sized shape."""

    candidate_index: int
    machine_type: str | None = None
    #: `{metric, headroom, limit, wave_size, group_size}` when the
    #: decision is wave-paced; None on a full fit or before one exists (180).
    quota_paced: dict[str, Any] | None = None


@runtime_checkable
class PlacementObserver(Protocol):
    """Operator intent in, placement attempt events out."""

    async def cancel_requested(self) -> bool: ...

    async def group_cancelled_at(self) -> datetime | None:
        """When ordinary group cancellation was committed, if still requested."""
        ...

    async def group_paused_at(self) -> datetime | None:
        """Return the group's pause timestamp if it is paused."""
        ...

    async def attempt_started(
        self,
        candidate_index: int,
        region: str,
        zone: str | None,
        machine_type: str,
        attempt: int,
        *,
        phase: str,
    ) -> SettledPlacement | None:
        """Returns where a shared decision sits when it differs from this start."""
        ...

    async def attempt_ended(
        self,
        candidate_index: int,
        attempt: int,
        outcome: str,
        reason_code: str | None,
        *,
        phase: str,
        # The candidate actually chosen next; eligibility can skip candidates.
        next_candidate_index: int | None = None,
        # The zone and shape a reservation insert named (stockout and held).
        zone: str | None = None,
        machine_type: str | None = None,
    ) -> SettledPlacement | None:
        """Returns where a shared decision settled: index and sized machine type."""
        ...

    async def current_placement(self) -> SettledPlacement | None:
        """Where the shared decision sits right now; a cheap read, never a move."""
        ...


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


@runtime_checkable
class RunnerPhaseAdmission(Protocol):
    """A phased runner accepts job-local authority from the durable worker."""

    def for_phase_admission(
        self, admit: Callable[[UUID], Awaitable[None]]
    ) -> JobRunner:
        """Return a job-local runner that checks its reservation before launch."""
        ...


class LaunchRecord(BaseModel):
    """What a VM runner is about to create, sent to the meter before the create call."""

    job_id: UUID
    #: The provider's id for this attempt (`ge-<job>-<phase>[-rN]` on Batch).
    attempt_key: str
    phase: str
    attempt: int
    machine_type: str
    region: str
    provisioning_model: str
    boot_disk_gib: int | None = None
    gpu_type: str | None = None
    gpu_count: int = 0
    #: The VM is created with a public address, which Google prices by the hour.
    external_ip: bool = False


class PhaseEnding(BaseModel):
    """A metered attempt the runner has finished with, before the job itself ends."""

    attempt_key: str
    running_at: datetime | None
    ended_at: datetime
    #: True when the phase completed; False when the runner replaced the attempt.
    completed: bool
    machine_type: str | None = None
    #: What the attempt used, as the lane measured it; None when it measured nothing.
    # Review note (PR 1374): a plain mapping keeps the port free of one lane's model;
    # its one consumer, the worker's record_close, validates it as PhaseUsage.
    usage: dict[str, Any] | None = None
    #: Prior Spot slices ended by exit 50001 (`running_at`, `ended_at` ISO strings).
    preempted_slices: list[dict[str, Any]] = Field(default_factory=list)


@runtime_checkable
class LaunchMeter(Protocol):
    """Records attempts for billing; it checks nothing and never refuses a launch."""

    async def launched(self, record: LaunchRecord) -> None:
        """Write the usage record for an attempt about to start."""
        ...

    async def started(self, attempt_key: str, running_at: datetime) -> None:
        """Record when an open attempt entered its billable running state."""
        ...

    async def ended(self, ending: PhaseEnding) -> None:
        """Close an attempt the runner finished with while the job runs on."""
        ...


@runtime_checkable
class RunnerLaunchMetering(Protocol):
    """A VM runner reports each attempt it creates to the usage books."""

    def use_launch_meter(self, meter: LaunchMeter) -> None:
        """Report every later launch to *meter*; the runner object stays the same."""
        ...


@runtime_checkable
class PhaseTreeSource(Protocol):
    """A remote runner whose output ingest reads from its shipped phase manifests."""

    async def phase_tree(self, handle: RunHandle) -> ManifestPath:
        """The job output's root, read from the bucket; nothing on this host."""
        ...
