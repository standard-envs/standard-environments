"""Down: PhaseManifest and an env version reference for a VM Secret Manager fetch.
Up: PhaseDone next to the manifest; SecretPayload is fetched only by the trusted VM.
"""

from __future__ import annotations

import hashlib
import lzma
import zlib
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ge_core.harbor.launcher_inputs import FrozenLauncherInputs
from ge_core.models.credential import AGENT_CREDENTIAL_FILES, CredentialMaterial
from ge_core.ports.gateway_route import GatewayRuntime
from ge_core.ports.runner import (
    JobSpec,
    RunStatus,
    TeamExecutionDescriptor,
    TeamRegrade,
    TeamRolePayload,
    TeamSeatPayload,
)

if TYPE_CHECKING:
    from ge_core.runner_images import TeamOperatorBinding

#: Placeholder scheme for a task bundle path inside a manifest's job config.
#: The VM resolves it by materialising the digest from the task CAS bucket.
TASK_PATH_SCHEME = "cas:"
#: Placeholder for the grader's regrade source: the agent phase's output tree.
SOURCE_PATH_PLACEHOLDER = "batch:agent"
#: Sandbox kwarg: the job's tasks have `[[steps]]` or a shared verifier, so its one
#: agent phase grades in place and no grader job follows; a trial regrades later.
GRADED_IN_PLACE = "graded_in_place"
#: Lane kwarg the worker stamps with a grader's measured `{"cores", "memory_mib"}`: the
#: largest its task, agent and model reached at their declared limits.
GRADER_PEAK = "grader_peak"
#: Lane kwarg the worker stamps with the most boot disk, in GiB, any agent phase of the
#: job's task used, over every agent and model.
AGENT_DISK_PEAK = "agent_disk_peak_gib"
#: Lane kwarg the worker stamps at a run-group child's launch with the boot disk, in
#: GB, its kept need counted, so the launch takes the disk its group's quota fit did.
KEPT_BOOT_DISK = "kept_boot_disk_gb"
#: Legacy inline payload accepted from older Batch launchers during rollout.
SECRET_ENV_NAME = "GE_BATCH_SECRET_PAYLOAD"
SECRET_VERSION_ENV_NAME = "GE_BATCH_SECRET_VERSION"
#: How `lzma.compress` output begins, which no text payload does.
COMPRESSED_PREFIX = b"\xfd7zXZ\x00"
#: OCI label baked at build (233a): the built checkout's HEAD. Workers
#: surface it (and warn on non-ancestry) but never refuse launch over it.
SOURCE_COMMIT_LABEL = "ge.source_commit"
#: OCI labels baked alongside it (233a): informational only, not read back.
SOURCE_BRANCH_LABEL = "ge.source_branch"
BUILT_AT_LABEL = "ge.built_at"


class BatchPhase(StrEnum):
    AGENT = "agent"
    GRADER = "grader"


class CasLocation(BaseModel):
    model_config = ConfigDict(frozen=True)

    bucket: str
    project: str


class ContainerLimits(BaseModel):
    """Limits a grader VM sets below its task's declaration so its trials fit it; they
    ride the grader's Batch job env, never a manifest an older runner would refuse."""

    model_config = ConfigDict(extra="forbid")

    cpus: int | None = None
    memory_mib: int | None = None


class PhaseManifest(BaseModel):
    """Everything the VM needs to run one phase, minus secrets."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    schema_version: Literal[1, 2, 3] = 1
    team_regrade: TeamRegrade | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    team_execution: TeamExecutionDescriptor | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    launcher_inputs: FrozenLauncherInputs | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    source_build_protocol: Literal[1, 2, 3] = 3
    job_id: UUID
    phase: BatchPhase
    #: Harbor `JobConfig` as a dict with `tasks[].path` rewritten to
    #: ``cas:<archive_digest>`` and, for the grader, `source_jobs[].path`
    #: set to `SOURCE_PATH_PLACEHOLDER`.
    harbor_job_config: dict[str, Any]
    task_archive_digests: list[str] = Field(default_factory=list)
    #: Skill overlays the agent names as `cas:<digest>/<folder>` in `agents[].skills`;
    #: the VM materialises only these, from `task_cas`.
    skill_overlay_digests: list[str] = Field(default_factory=list)
    task_cas: CasLocation
    #: U9: where this phase writes its tree (the shared CAS); None only on a manifest
    #: written before U9, which the runner now refuses (#710).
    tree_cas: CasLocation | None = None
    #: Layer-manifest digest of the agent phase's runner job dir (grader only).
    source_output_digest: str | None = None
    #: 182: whose id the source digest's own directory layout uses -- the
    #: same job by default (in-job advance), a foreign job for a regrade.
    source_job_id: UUID | None = None
    #: A trial-level regrade's one trial in that tree; None regrades every trial
    #: it holds (an in-job advance or a whole-job regrade).
    source_trial_name: str | None = None
    extra_env: dict[str, str] = Field(default_factory=dict)
    #: Local image reference -> registry reference pinned by digest. The VM
    #: pulls the right-hand side and tags it as the left so a task that names
    #: a local-only image (`ge-minimal:0.1.0`) resolves without a rewrite.
    images: dict[str, str] = Field(default_factory=dict)
    #: `pydantic.TypeAdapter(ModelRoute).dump_python(mode="json")`, or None.
    model_route: dict[str, Any] | None = None
    #: The submit-time gateway route (233b), `GatewayChannel.as_mapping()`, or
    #: None. Typed here so a runner built before this field changes the schema
    #: hash and is refused, instead of silently ignoring the frozen channel.
    gateway_channel: dict[str, Any] | None = None
    submitted_by: str | None = None
    n_concurrent_trials: int | None = None

    @field_validator("schema_version", mode="before")
    @classmethod
    def _integer_version(cls, value: object) -> int:
        """Keep floats and booleans from selecting a manifest reader."""
        if type(value) is not int:
            raise ValueError("expected an integer schema version")
        return value

    @model_validator(mode="after")
    def _team_phase(self) -> Self:
        """Only a team's single agent phase can carry a v2 descriptor."""
        team = self.team_execution
        if self.team_regrade is not None:
            if (
                self.schema_version != 3
                or team is not None
                or self.phase is not BatchPhase.GRADER
                or not self.source_output_digest
                or self.source_job_id is None
                or self.n_concurrent_trials != 1
                or self.task_archive_digests != [self.team_regrade.task_digest]
            ):
                raise ValueError("invalid team regrade")
            return self
        if team is None:
            if self.schema_version != 1:
                raise ValueError("missing team descriptor")
            return self
        if (
            self.schema_version != 2
            or self.phase is not BatchPhase.AGENT
            or self.task_archive_digests != [team.task_digest]
            or self.n_concurrent_trials != 1
            or self.source_job_id is not None
            or self.source_output_digest is not None
            or self.source_trial_name is not None
        ):
            raise ValueError("invalid team phase")
        return self

    def digest(self) -> str:
        """Bind the worker and VM to identical paths, source trial, images and roles."""
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()

    @field_validator("images")
    @classmethod
    def images_are_registry_digests(cls, value: dict[str, str]) -> dict[str, str]:
        for local, remote in value.items():
            if "@sha256:" not in remote or "/" not in remote:
                raise ValueError(f"image for {local!r} is not a registry digest ref")
        return value

    @field_validator("task_archive_digests")
    @classmethod
    def digests_are_sha256(cls, value: list[str]) -> list[str]:
        for digest in value:
            if not digest.startswith("sha256:") or len(digest) != 71:
                raise ValueError(f"not a sha256 digest: {digest!r}")
        return value


class InstalledTeamOperator(BaseModel):
    """Deployment-owned identity and Harbor entry points for one operator revision."""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    contract_id: UUID
    image: str
    agent: str
    environment: str
    verifier: str

    @field_validator("agent", "environment", "verifier")
    @classmethod
    def _entry_point(cls, path: str) -> str:
        """Require an importable module and class name."""
        module, _, name = path.partition(":")
        if not name.isidentifier() or not all(
            p.isidentifier() for p in module.split(".")
        ):
            raise ValueError("expected module:class")
        return path

    @field_validator("image")
    @classmethod
    def _pin(cls, image: str) -> str:
        """An installation names an immutable canonical image."""
        from ge_core.harbor.source_approval import image_digest, pinned_image

        image_digest(image)
        if pinned_image(image) != image:
            raise ValueError("expected a canonical registry digest reference")
        return image


class OperatorApproval(BaseModel):
    """Independent worker approval of the exact manifest and operator inputs."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    installed: InstalledTeamOperator = Field(repr=False)
    runner_image: str
    manifest_digest: str
    contract: bytes | None = Field(
        default=None, repr=False, exclude_if=lambda value: value is None
    )

    def bind(self, manifest: PhaseManifest) -> TeamOperatorBinding:
        """Check the exact public phase against its worker-owned secret before CAS."""
        from ge_core.harbor.team_contract import TeamExecutionContract
        from ge_core.runner_images import TeamOperatorBinding

        descriptor = manifest.team_execution or manifest.team_regrade
        if descriptor is None or self.manifest_digest != manifest.digest():
            raise ValueError("operator phase differs from approved manifest")
        if manifest.team_execution is not None:
            TeamExecutionContract.verify(self.contract or b"", manifest.team_execution)
        elif self.contract is not None:
            raise ValueError("regrade cannot carry a roster")
        return TeamOperatorBinding(
            descriptor, self.runner_image, self.installed.image, self.installed
        )


def _one_sign_in(seat: TeamSeatPayload) -> TeamSeatPayload:
    """*seat* with its sign-in file once: the runner writes the file from one variable
    and drops the copies, which only a verifier reads."""
    if seat.credential is None:
        return seat
    env = dict(seat.credential.env)
    for file in AGENT_CREDENTIAL_FILES:
        if file.blob_env in env:
            for copy in set(file.superseded_env) - {file.blob_env}:
                env.pop(copy, None)
    credential = seat.credential.model_copy(update={"env": env})
    return seat.model_copy(update={"credential": credential})


class SecretPayload(BaseModel):
    """Role credentials for one phase. Lives only in Secret Manager + VM env."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    approval: OperatorApproval | None = Field(
        default=None, repr=False, exclude_if=lambda value: value is None
    )
    team_roles: TeamRolePayload | None = Field(
        default=None, repr=False, exclude_if=lambda value: value is None
    )
    credential: CredentialMaterial | None = None
    judge_credential: CredentialMaterial | None = None
    litellm_key: str | None = None
    gateway_runtime: GatewayRuntime | None = None
    #: The grader's own gateway key, when its judge spends a saved API key.
    judge_gateway_runtime: GatewayRuntime | None = None
    #: Saved task secrets by host variable, for the variables the tasks declare.
    task_secrets: dict[str, str] = Field(default_factory=dict)

    @classmethod
    def for_phase(cls, spec: JobSpec, phase: BatchPhase) -> Self:
        """Strip participants before encoding a regrade, preserving legacy gateways."""
        agent = phase is BatchPhase.AGENT
        hosted = (
            spec.team_execution is not None
            or spec.team_roles is not None
            or spec.team_regrade
        )
        roles = spec.team_roles if agent else None
        if roles is not None and roles.roster is not None:
            roles = roles.model_copy(
                update={"seats": {n: _one_sign_in(s) for n, s in roles.seats.items()}}
            )
        payload = cls(
            team_roles=roles,
            credential=spec.credential if agent else None,
            judge_credential=spec.judge_credential,
            litellm_key=spec.litellm_key if agent or not hosted else None,
            gateway_runtime=spec.gateway_runtime if agent or not hosted else None,
            judge_gateway_runtime=spec.judge_gateway_runtime,
            task_secrets=spec.task_secrets,
        )
        payload.check_team(spec.job_id, spec.team_execution if agent else None)
        return payload

    def stored(self) -> bytes:
        """The bytes for Secret Manager, which holds 65,536. A plain team's go by lzma:
        zlib looks back 32 KB, so a login many agents share went in many times."""
        raw = self.model_dump_json().encode()
        plain = self.team_roles is not None and self.team_roles.roster is not None
        # Review finding (limit the size or number packed at once) shown invalid: no
        # incident asks for a cap (Code rule 12). No real CLI login was measured; the
        # sizes from made-up logins are in ADR-0095, "Size of the secret".
        return lzma.compress(raw) if plain else raw

    @classmethod
    def from_stored(cls, data: bytes) -> Self:
        """Decode bytes produced by `stored` (or pre-2026-12-24 zlib payloads)."""
        if data.startswith(COMPRESSED_PREFIX):
            data = lzma.decompress(data)
        elif data.startswith(b"x\xda"):
            data = zlib.decompress(data)
        return cls.model_validate_json(data.decode("utf-8"))

    def check_team(self, job_id: UUID, team: TeamExecutionDescriptor | None) -> None:
        """Check the private bindings against the public attempt in either direction."""
        roles = self.team_roles
        if roles is None and team is None:
            return
        # A plain team has no public descriptor: its roster travels with its grants.
        if (
            roles is None
            or roles.job_id != job_id
            or (team is None) != (roles.roster is not None)
            or (
                team is not None
                and (
                    roles.contract_digest != team.contract_digest
                    or len(roles.seats) > team.seat_count
                )
            )
            or self.credential is not None
            or self.litellm_key is not None
            or self.gateway_runtime is not None
        ):
            raise ValueError("team credentials do not match the phase")

    def __repr__(self) -> str:
        """Omit seat identities and grants along with credential values."""
        return (
            f"SecretPayload(credential={self.credential!r}, "
            f"judge_credential={self.judge_credential!r}, "
            f"litellm_key={'set' if self.litellm_key else 'unset'}, "
            f"gateway_runtime={'set' if self.gateway_runtime else 'unset'}, "
            "judge_gateway_runtime="
            f"{'set' if self.judge_gateway_runtime else 'unset'}, "
            f"task_secrets=[{', '.join(sorted(self.task_secrets))}])"
        )

    __str__ = __repr__


class PhaseDone(BaseModel):
    """The VM's terminal report. Written last; absent means the phase died."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    job_id: UUID
    phase: BatchPhase
    status: RunStatus
    harbor_exit_code: int | None = None
    error: str | None = None
    #: Layer-manifest digest of the whole runner job dir in the manifest's `tree_cas`.
    output_digest: str
    started_at: datetime
    finished_at: datetime
    runner_image: str | None = None
    #: `image reference -> sha256 digest` for images the phase pulled/built.
    image_digests: dict[str, str] = Field(default_factory=dict)
    #: The Harbor commit the VM ran, for ingest to stamp on the trials it graded; only
    #: a VM a new worker launched writes it, since a VM runs its worker's ge-core.
    harbor_commit: str | None = None


def manifest_object(job_id: UUID, phase: BatchPhase) -> str:
    return f"jobs/{job_id}/{phase.value}/manifest.json"


def done_object(job_id: UUID, phase: BatchPhase) -> str:
    return f"jobs/{job_id}/{phase.value}/done.json"


def usage_object(job_id: UUID, phase: BatchPhase) -> str:
    """What the phase used (`gcp_batch.usage.PhaseUsage`), written before done.json."""
    return f"jobs/{job_id}/{phase.value}/usage.json"


def error_object(job_id: UUID, phase: BatchPhase) -> str:
    """Written by the runner when it dies before `done.json`; text, not JSON."""
    return f"jobs/{job_id}/{phase.value}/error.txt"
