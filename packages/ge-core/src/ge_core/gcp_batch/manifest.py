"""What crosses the worker/VM boundary, and in which direction.

Down: a `PhaseManifest` (non-secret, in the batch bucket) plus a
`SecretPayload` (Secret Manager, injected as one env var). Up: a `PhaseDone`
next to the manifest. Nothing else is shared; the VM never sees the platform
GCP credential and the worker never sees the VM's filesystem.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator

from ge_core.models.credential import CredentialMaterial
from ge_core.ports.gateway_route import GatewayChannel, GatewayRuntime
from ge_core.ports.model_gateway import ModelRoute
from ge_core.ports.runner import RunStatus

#: Placeholder scheme for a task bundle path inside a manifest's job config.
#: The VM resolves it by materialising the digest from the task CAS bucket.
TASK_PATH_SCHEME = "cas:"
#: Placeholder for the grader's regrade source: the agent phase's output tree.
SOURCE_PATH_PLACEHOLDER = "batch:agent"
#: Env var Batch injects from Secret Manager; carries a `SecretPayload` JSON.
SECRET_ENV_NAME = "GE_BATCH_SECRET_PAYLOAD"
#: OCI label baked into the runner image at build (187): `manifest_schema_hash()`
#: of the `ge_core` it ships.
MANIFEST_SCHEMA_LABEL = "ge.manifest_schema"
#: OCI label baked alongside it: the `ge_core` version, informational only.
CORE_VERSION_LABEL = "ge.ge_core_version"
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


class PhaseManifest(BaseModel):
    """Everything the VM needs to run one phase, minus secrets."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    source_build_protocol: Literal[1, 2, 3] = 3
    job_id: UUID
    phase: BatchPhase
    #: Harbor `JobConfig` as a dict with `tasks[].path` rewritten to
    #: ``cas:<archive_digest>`` and, for the grader, `source_jobs[].path`
    #: set to `SOURCE_PATH_PLACEHOLDER`.
    harbor_job_config: dict[str, Any]
    task_archive_digests: list[str] = Field(default_factory=list)
    task_cas: CasLocation
    #: Layer-manifest digest of the agent phase's runner job dir (grader only).
    source_output_digest: str | None = None
    #: 182: whose id the source digest's own directory layout uses -- the
    #: same job by default (in-job advance), a foreign job for a regrade.
    source_job_id: UUID | None = None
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


class SecretPayload(BaseModel):
    """Role credentials for one phase. Lives only in Secret Manager + VM env."""

    model_config = ConfigDict(extra="forbid")

    credential: CredentialMaterial | None = None
    judge_credential: CredentialMaterial | None = None
    litellm_key: str | None = None
    gateway_runtime: GatewayRuntime | None = None

    def __repr__(self) -> str:
        return (
            f"SecretPayload(credential={self.credential!r}, "
            f"judge_credential={self.judge_credential!r}, "
            f"litellm_key={'set' if self.litellm_key else 'unset'}, "
            f"gateway_runtime={'set' if self.gateway_runtime else 'unset'})"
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
    #: Layer-manifest digest of the whole runner job dir in the batch bucket.
    output_digest: str
    started_at: datetime
    finished_at: datetime
    runner_image: str | None = None
    #: `image reference -> sha256 digest` for images the phase pulled/built.
    image_digests: dict[str, str] = Field(default_factory=dict)


#: Bump when a boundary validator's semantics change without a field change
#: (e.g. `images_are_registry_digests`); the JSON schema cannot see those.
BOUNDARY_CONTRACT_VERSION = 1


def manifest_schema_hash() -> str:
    """187: stable across runs; changes iff a field of any model that crosses
    the worker/VM boundary (manifest, secret payload, done record) changes."""
    boundary = (PhaseManifest, SecretPayload, PhaseDone)
    canonical = json.dumps(
        {
            "contract_version": BOUNDARY_CONTRACT_VERSION,
            **{m.__name__: _order_insensitive(m.model_json_schema()) for m in boundary},
            # `model_route` and `gateway_channel` travel as plain dicts; the VM
            # validates each typed.
            "ModelRoute": _order_insensitive(_model_route_schema()),
            "GatewayChannel": _order_insensitive(_gateway_channel_schema()),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def _model_route_schema() -> dict[str, Any]:
    return TypeAdapter(ModelRoute).json_schema()


def _gateway_channel_schema() -> dict[str, Any]:
    return TypeAdapter(GatewayChannel).json_schema()


def _order_insensitive(node: Any) -> Any:
    """Sort the JSON Schema arrays whose order carries no meaning (`required`,
    `enum`) so a field reorder is not read as schema drift."""
    if isinstance(node, dict):
        return {
            key: sorted(value, key=json.dumps)
            if key in {"required", "enum"} and isinstance(value, list)
            else _order_insensitive(value)
            for key, value in node.items()
        }
    if isinstance(node, list):
        return [_order_insensitive(item) for item in node]
    return node


def manifest_object(job_id: UUID, phase: BatchPhase) -> str:
    return f"jobs/{job_id}/{phase.value}/manifest.json"


def done_object(job_id: UUID, phase: BatchPhase) -> str:
    return f"jobs/{job_id}/{phase.value}/done.json"


def error_object(job_id: UUID, phase: BatchPhase) -> str:
    """Written by the runner when it dies before `done.json`; text, not JSON."""
    return f"jobs/{job_id}/{phase.value}/error.txt"
