"""Configuration -- the local/cloud switch.

Every port has exactly one setting choosing its implementation, and
`ge_core.adapters.factory` is the only module that reads them. That pairing is
what makes SPEC 2's "everything runnable locally" real: a laptop reproduces the
whole loop with no environment variables set at all, because every default here
is the local one -- filesystem blobs, a natively-installed Postgres, and Docker
only where Harbor actually needs it (running task containers).

Defaults are deliberately not "safe but useless". `GE_RUNNER__ENVIRONMENT` is
`docker` because that is what a contributor's laptop has; the GKE move is the
same flag with a different value (D12), which is the entire promised cost of
the cloud migration.

Nested settings use a double underscore:

    GE_STORAGE__BACKEND=gcs
    GE_RUNNER__ENVIRONMENT=gke
    GE_METER__DEFAULT_MAX_JOB_USD=25
"""

from __future__ import annotations

import ipaddress
import re
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import unquote, urlsplit

from pydantic import (
    BaseModel,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from ge_core.gcp_batch.placement import (
    DEFAULT_US_ZONES,
    PlacementCandidate,
    machine_memory_mb,
    machine_vcpus,
)
from ge_core.gcs_http import DEFAULT_HTTP_POOL_SIZE
from ge_core.ports.gateway_route import reject_gateway_url_userinfo
from ge_core.relay.connector_config import RELAY_HOST_PATTERN
from ge_core.storage_stream import (
    DEFAULT_UPLOAD_CONCURRENCY,
    UPLOAD_CHUNK_BYTES,
    validate_upload_chunk,
)

SERVICE_ACCOUNT_EMAIL_PATTERN = r"^[a-z0-9-]+@[a-z0-9-]+\.iam\.gserviceaccount\.com$"


def _default_data_dir() -> Path:
    """Local state lives under the working directory by default.

    Not `~/.ge`: two checkouts of the platform on one machine must not share a
    blob store, or a digest collision test in one becomes a mystery in the
    other.
    """
    return Path.cwd() / ".ge-data"


def default_mcp_catalog_root() -> Path:
    """Source-checkout default for the reviewed MCP catalog."""
    return Path(__file__).resolve().parents[4] / "catalog" / "mcp"


class StorageBackend(StrEnum):
    LOCAL = "local"
    GCS = "gcs"


class IdentityBackend(StrEnum):
    DEV_HEADER = "dev_header"  # D2: no auth in the POC
    OIDC = "oidc"


class RunnerEnvironment(StrEnum):
    """Harbor's `--env` provider.

    Named for Harbor's values rather than ours, so the setting is the flag.
    Adding `modal` is a member here, a lane row and a factory branch (SPEC 8.7).
    """

    DOCKER = "docker"
    GKE = "gke"
    #: Not a Harbor provider: the GE lane that runs the whole trial inside a
    #: GCP Batch VM (ticket 121). Selected per job, never the worker default.
    GCPBATCH = "gcpbatch"


#: Every lane a worker can run; a stored row may name one that has since left.
LIVE_LANES = frozenset(member.value for member in RunnerEnvironment)


def retired_lane_refusal(provider: str) -> str | None:
    """Why no worker runs `provider`, or None for a current lane; a stored row can
    name a lane that has since left (awsbatch, ec2)."""
    if provider in LIVE_LANES:
        return None
    return f"the {provider} lane is retired: no worker runs it"


class QueueBackend(StrEnum):
    MEMORY = "memory"
    CLOUD_TASKS = "cloud_tasks"


class MeterBackend(StrEnum):
    NOOP = "noop"
    LITELLM = "litellm"


class SecretsBackend(StrEnum):
    """Where credential material lives (SPEC 8.4j, ticket 101).

    `file` is the laptop answer -- mode-0600 files under `data_dir`. `kms` is
    the deployed one, where `secret_ref` becomes a Secret Manager resource
    name. Nothing else changes: the column stores a reference either way, which
    is what makes this a wiring switch rather than a migration.
    """

    FILE = "file"
    KMS = "kms"


class StorageSettings(BaseModel):
    """Object storage backend, bucket and upload settings."""

    backend: StorageBackend = StorageBackend.LOCAL
    #: Unset means "under `data_dir`" -- read it through `Settings.storage_root`
    #: so moving `data_dir` moves everything with it.
    root: Path | None = None
    bucket: str | None = None  # GCS only
    project: str | None = None
    signing_service_account: str | None = None
    #: HTTPS connections per GCS host and the adapter's concurrent-call bound.
    http_pool_size: int = Field(default=DEFAULT_HTTP_POOL_SIZE, gt=0)
    #: How many objects a layered upload or a publish's presence check has in flight.
    #:
    #: Measured on the 480-member APEX publication: the uploader put one object
    #: at a time and moved 11.3 GB in 28 minutes, which is ~7 MB/s on a
    #: gigabit-class link. The bottleneck is per-request latency, not
    #: bandwidth, and the fix is to have more than one request outstanding.
    #: 32 is deliberately below the 100-writes-per-second-per-object-prefix
    #: guidance and leaves the API-call bound (`http_pool_size`) as the outer
    #: limit. Set to 1 to get the old strictly-serial behaviour back.
    upload_concurrency: int = Field(default=DEFAULT_UPLOAD_CONCURRENCY, gt=0)
    #: Bytes per GCS resumable upload request; Google requires a 256 KiB multiple.
    upload_chunk_bytes: int = UPLOAD_CHUNK_BYTES

    @field_validator("upload_chunk_bytes")
    @classmethod
    def upload_chunk_is_valid(cls, value: int) -> int:
        """Refuse a chunk size GCS would reject, at load rather than mid-upload."""
        return validate_upload_chunk(value)

    @model_validator(mode="after")
    def gcs_requires_bucket_project_and_signer(self) -> StorageSettings:
        if self.backend is not StorageBackend.GCS:
            return self
        if not (self.bucket or "").strip():
            raise ValueError("GCS storage requires a nonempty bucket")
        if not (self.project or "").strip():
            raise ValueError("GCS storage requires a nonempty project")
        if not (self.signing_service_account or "").strip():
            raise ValueError("GCS storage requires signing_service_account")
        return self


class IdentitySettings(BaseModel):
    backend: IdentityBackend = IdentityBackend.DEV_HEADER
    #: Which header the dev provider trusts. Configurable so the name never
    #: reaches route code (SPEC 7 identity seam).
    dev_header: str = "X-Dev-User"
    #: Principal returned when the header is absent, so `curl` works on a fresh
    #: checkout. Set to None to require the header even locally.
    dev_default_user_id: str | None = "dev-contributor"
    #: JSON file of fixture principals, overriding the built-in three.
    dev_fixtures_path: Path | None = None
    api_key_prefix: str = "ge-sk-"  # CLI/CI auth, provider-independent
    oidc_issuer: str | None = None
    oidc_audience: str | None = None
    workos_client_id: str | None = None
    #: **The private-by-default switch** (D17, R1/R25). Read only by
    #: `ge_core.models.task.default_visibility_for_new_tasks`, which is the one
    #: place in the system that answers "what visibility does a newly created
    #: task get?".
    #:
    #: It lives beside `backend` because it is the *same* question. Private by
    #: default is meaningless without user identity: pre-auth there is one dev
    #: principal and no owner to be private from, so everything is public. The
    #: moment `backend` becomes `oidc` there are real user ids, and
    #: user-authored tasks default to `private` with no further change --
    #: deriving it from `backend` is what makes the P4 flip automatic rather
    #: than a thing someone has to remember.
    #:
    #: Set this to force the post-auth behaviour early (or the pre-auth
    #: behaviour late); leaving it None derives from `backend`. Typed `str`
    #: rather than `TaskVisibility` only to keep `ge_core.config` from
    #: importing `ge_core.models`, which would be an import cycle -- the value
    #: is coerced and validated at the single point of use.
    default_task_visibility: str | None = None

    @field_validator("api_key_prefix")
    @classmethod
    def _prefix_shape(cls, value: str) -> str:
        # Token-safe and distinctive; a JWT-like prefix would swallow bearer
        # tokens meant for the OIDC delegate (SPEC 402).
        if len(value) < 4 or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
            raise ValueError(
                f"api_key_prefix must be >=4 chars of [A-Za-z0-9_-] (SPEC 402): "
                f"{value!r}"
            )
        if not value.endswith("-"):
            raise ValueError(f"api_key_prefix must end with '-' (SPEC 402): {value!r}")
        if value.startswith("eyJ"):
            raise ValueError(
                f"api_key_prefix must not be a JWT-like prefix (SPEC 402): {value!r}"
            )
        return value


class RunnerSettings(BaseModel):
    #: Upstream registry host -> owned mirror repository prefix; digests stay fixed.
    #: Local Docker uses the host's registry credentials for these repositories.
    source_image_mirrors: dict[str, str] = Field(default_factory=dict)
    environment: RunnerEnvironment = RunnerEnvironment.DOCKER
    harbor_bin: str = "harbor"
    #: Where job configs, handle files, and Harbor's `jobs/` output live. The
    #: handle file is what lets `status()` and `collect()` work after a restart,
    #: so this must be durable storage in any real deployment. Unset means
    #: "under `data_dir`" -- read it through `Settings.runner_work_dir`.
    work_dir: Path | None = None
    n_concurrent_trials: int | None = None  # None leaves Harbor's default alone
    startup_timeout_seconds: int = 30
    #: The runner-code wheels a deployed image carries (`write_manifest`); unset
    #: builds them from this process's checkout.
    code_wheels_dir: Path | None = None
    #: The lanes this deployment launches trials on; None is every lane. The
    #: hosted VM sets `["gcpbatch"]` so no trial runs on the VM itself.
    allowed_lanes: frozenset[RunnerEnvironment] | None = None

    def lane_refusal(self, provider: str) -> str | None:
        """Why this deployment will not launch on `provider`, or None."""
        if retired := retired_lane_refusal(provider):
            return retired
        if self.allowed_lanes is None or provider in self.allowed_lanes:
            return None
        allowed = ", ".join(sorted(self.allowed_lanes))
        return f"this deployment launches trials only on {allowed}, not {provider}"


class QueueSettings(BaseModel):
    backend: QueueBackend = QueueBackend.MEMORY
    lease_seconds: int = 300
    max_attempts: int = 3
    project_id: str | None = None  # Cloud Tasks only
    location: str | None = None
    queue_name: str | None = None


class TemporalSettings(BaseModel):
    """Shared workflow control plane; payloads carry logical identities only."""

    def for_deployment(self, deployment: str) -> TemporalSettings:
        """Job-execution names for one deployment, so stacks on one namespace never
        take each other's workflows, passes or sweeps (`Settings.job_temporal`)."""
        return type(self).model_validate(
            {
                **self.model_dump(),
                "run_task_queue": f"{self.run_task_queue}.{deployment}",
                "control_task_queue": f"{self.control_task_queue}.{deployment}",
                "import_task_queue": f"{self.import_task_queue}.{deployment}",
                "score_task_queue": f"{self.score_task_queue}.{deployment}",
                "finish_task_queue": f"{self.finish_task_queue}.{deployment}",
                "dispatcher_workflow_id": f"{self.dispatcher_workflow_id}.{deployment}",
                "score_drain_workflow_id": (
                    f"{self.score_drain_workflow_id}.{deployment}"
                ),
                "catalog_search_workflow_id": (
                    f"{self.catalog_search_workflow_id}.{deployment}"
                ),
                "gateway_cleanup_workflow_id": (
                    f"{self.gateway_cleanup_workflow_id}.{deployment}"
                ),
            }
        )

    endpoint: str = "localhost:7233"
    namespace: str = "default"
    run_task_queue: str = "ge-runs"
    #: Dispatcher and scheduled activities; served by exactly one process.
    control_task_queue: str = "ge-runs-control"
    #: Repository imports, apart from the control queue so they never take its slots.
    import_task_queue: str = "ge-repo-imports"
    #: The score drain, apart from the control queue so rescoring never starves it.
    score_task_queue: str = "ge-scores"
    #: Steps that walk a run's tree, apart from the workflows that tree would stall.
    finish_task_queue: str = "ge-finish"
    #: Host-lane jobs' queue on this host; unset derives one kept in the work dir.
    local_task_queue: str | None = None
    dispatcher_workflow_id: str = "job-dispatcher"
    score_drain_workflow_id: str = "score-drain"
    catalog_search_workflow_id: str = "catalog-search-index"
    gateway_cleanup_workflow_id: str = "gateway-cleanup"
    dataset_task_queue: str = "ge-dataset-publish"
    runner_image_task_queue: str = Field(default="ge-runner-images", min_length=1)
    # Off by default: auto image publish runs a dataset's build.sh on the build
    # host, so an operator opts in only once builds are isolated (ticket 175).
    dataset_auto_publish_images: bool = False
    #: mTLS for a frontend that requires client certificates; unset is plaintext.
    tls_ca_file: Path | None = None
    tls_cert_file: Path | None = None
    tls_key_file: Path | None = None
    #: The name on the server certificate, when the endpoint is a tunnel or an IP.
    tls_server_name: str | None = None

    @model_validator(mode="after")
    def _client_identity_is_whole(self) -> TemporalSettings:
        """Require the certificate and key to be configured together."""
        if (self.tls_cert_file is None) != (self.tls_key_file is None):
            raise ValueError("tls_cert_file and tls_key_file are set together")
        return self

    @model_validator(mode="after")
    def _own_queues_are_separate(self) -> TemporalSettings:
        """Imports and scores never take another worker's slots, and trusted signing
        never shares an ordinary activity queue."""
        shared = (
            "dataset_task_queue",
            "run_task_queue",
            "control_task_queue",
            "local_task_queue",
        )
        # Review note: `for_deployment` validates again, so this also compares scoped
        # names: `local_task_queue="ge-finish.prod"` is refused for deployment `prod`.
        for queue, others in (
            ("import_task_queue", shared),
            ("score_task_queue", (*shared, "import_task_queue")),
            ("finish_task_queue", (*shared, "import_task_queue", "score_task_queue")),
            (
                "runner_image_task_queue",
                (
                    *shared,
                    "import_task_queue",
                    "score_task_queue",
                    "finish_task_queue",
                ),
            ),
        ):
            for name in others:
                if getattr(self, queue) == getattr(self, name):
                    raise ValueError(f"{queue} must differ from {name}")
        return self


class RetiredLiteLlmGatewaySettings(BaseModel):
    """Trusted retired control plane and the admin key that belongs to it."""

    base_url: str = Field(min_length=1)
    master_key: str = Field(min_length=1)
    identity_token_audience: str | None = None
    runtime_base_url: str | None = None

    @field_validator("base_url", "runtime_base_url")
    @classmethod
    def gateway_url_has_no_userinfo(
        cls, value: str | None, info: ValidationInfo
    ) -> str | None:
        """Refuse userinfo in either retained gateway address."""
        if value is not None:
            reject_gateway_url_userinfo(value, setting=f"retired {info.field_name}")
        return value

    @field_validator("runtime_base_url")
    @classmethod
    def runtime_base_url_is_bare_origin(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urlsplit(value.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("retired runtime base URL must be http(s)")
        if parsed.path.strip("/") or parsed.query or parsed.fragment:
            raise ValueError("retired runtime base URL must be a bare origin")
        return value


_SEED_PROOF_RELATIVE = Path("okf") / "research" / "gateway-smokes.json"


def _default_smoke_proof_seed() -> Path | None:
    """The committed gateway-smoke ledger of the enclosing checkout, if any.
    Proofs bind to pin and source digest, so another pin promotes nothing."""
    package_root = Path(__file__).resolve().parents[4]
    for start in (Path.cwd(), package_root):
        for root in (start, *start.parents):
            candidate = root / _SEED_PROOF_RELATIVE
            if candidate.is_file():
                return candidate
    return None


class RegistrySettings(BaseModel):
    """Retained-registry inputs beyond the data-dir snapshot itself."""

    #: Committed, sanitized gateway-smoke ledger read beneath the data-dir
    #: ledger. Unset means "the checkout's `okf/research/gateway-smokes.json`".
    smoke_proof_seed: Path | None = Field(default_factory=_default_smoke_proof_seed)


#: Names only Docker Desktop resolves; a VM anywhere else has no such host.
_DOCKER_ONLY_GATEWAY_HOSTS = frozenset({"host.docker.internal", "localhost"})


class MeterSettings(BaseModel):
    backend: MeterBackend = MeterBackend.NOOP
    #: Per-job ceiling applied when a user has no explicit one. None means
    #: unlimited, which is the POC default -- metering is stubbed in P0.
    default_max_job_usd: float | None = None
    #: Starting account balance. None means unmetered; set it to make the local
    #: meter behave like production without a LiteLLM proxy.
    default_balance_usd: float | None = None
    litellm_base_url: str | None = None
    litellm_master_key: str | None = None
    #: Cloud Run audience for IAM-authenticated management requests.
    litellm_identity_token_audience: str | None = None
    #: Impersonated (or service-account) ADC file that mints that token; ambient
    #: ADC stays free for storage. Unset falls back to ambient ADC.
    litellm_identity_credentials_file: str | None = None
    #: The gateway address agent containers dial when it differs from the
    #: control-plane URL (local Docker: `http://host.docker.internal:4000`).
    litellm_runtime_base_url: str | None = None
    #: The address Settings shows beside an SE key; unset shows the runtime one.
    litellm_public_base_url: str | None = None
    #: Shared secret LiteLLM's hook sends to ask for a saved key on its first use
    #: (`/internal/gateway/saved-keys`); unset refuses that route.
    gateway_hook_token: str | None = None
    #: Per-lane override of the runtime address, keyed by runner environment
    #: (`{"gcpbatch": "https://gateway.example"}`); a VM cannot dial Docker's host.
    litellm_runtime_base_urls: dict[str, str] = Field(default_factory=dict)
    #: Trusted prior control planes kept only until their retained routes close.
    litellm_retired_gateways: list[RetiredLiteLlmGatewaySettings] = Field(
        default_factory=list
    )

    @field_validator(
        "litellm_base_url", "litellm_runtime_base_url", "litellm_public_base_url"
    )
    @classmethod
    def gateway_url_has_no_userinfo(
        cls, value: str | None, info: ValidationInfo
    ) -> str | None:
        """Refuse userinfo in management, runtime and public gateway addresses."""
        if value is not None:
            reject_gateway_url_userinfo(value, setting=str(info.field_name))
        return value

    @field_validator("litellm_runtime_base_urls")
    @classmethod
    def runtime_base_urls_are_bare_origins(
        cls, value: dict[str, str]
    ) -> dict[str, str]:
        for lane, url in value.items():
            reject_gateway_url_userinfo(url, setting="litellm_runtime_base_urls")
            parsed = urlsplit(url.strip())
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError(f"runtime base URL for lane {lane!r} must be http(s)")
            if parsed.path.strip("/") or parsed.query or parsed.fragment:
                raise ValueError(
                    f"runtime base URL for lane {lane!r} must be a bare origin"
                )
        return value

    def runtime_base_url_for(self, environment: str) -> str | None:
        """The gateway address containers on `environment` dial, or the shared one."""
        return self.litellm_runtime_base_urls.get(
            environment, self.litellm_runtime_base_url
        )

    def cloud_unreachable_host(self, environment: str) -> str | None:
        """The gateway host a cloud VM on `environment` could never dial, else None."""
        url = self.runtime_base_url_for(environment) or self.litellm_base_url
        return self.unreachable_gateway_host(url)

    @staticmethod
    def unreachable_gateway_host(url: str | None) -> str | None:
        """Return a host that cannot be dialed from a cloud runner, if present."""
        host = urlsplit(url).hostname if url else None
        if not host:
            return None
        if host in _DOCKER_ONLY_GATEWAY_HOSTS or host.endswith(".localhost"):
            return host
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return None
        if address.is_loopback or address.is_link_local or address.is_unspecified:
            return host
        mapped = getattr(address, "ipv4_mapped", None)
        if mapped is not None and (
            mapped.is_loopback or mapped.is_link_local or mapped.is_unspecified
        ):
            return host
        return None


class GcpBatchSettings(BaseModel):
    """The GCP Batch estate by name (`infra/gcpbatch`) plus per-job VM defaults.
    Unset estate names refuse `gcpbatch` at submit, never at VM start."""

    project: str | None = None
    region: str | None = None
    #: Staging + output bucket (`jobs/<id>/<phase>/…` and a CAS of outputs).
    bucket: str | None = None
    #: Boot image (family self-link). Stock Batch image: empty Docker cache.
    boot_image: str = (
        "projects/batch-custom-image/global/images/family/batch-debian-12-official"
    )
    #: Dataset org -> baked boot image family with that dataset's images
    #: (`scripts/bake_batch_boot_image.py`). Unlisted datasets use `boot_image`.
    dataset_boot_images: dict[str, str] = {}
    #: Per-VM pd-balanced boot disk unless the launch names `disk_gb` (415);
    #: Google's stock Batch image is 30 GB, apex worlds ask 20 GB more.
    boot_disk_gb: int = 50
    #: The largest boot disk a launch may name (`sandbox.disk_gb`); the schema's
    #: 2000 is shape, this is the estate's policy (Codex, PR 392).
    boot_disk_gb_max: int = 500
    #: `STANDARD` or `SPOT` (spot needs PREEMPTIBLE_CPUS quota; a preempted
    #: phase is re-run from scratch).
    provisioning_model: str = "STANDARD"
    #: Each VM takes a temporary public address, so its traffic skips Cloud NAT's
    #: per-GiB fee; the VPC still denies all ingress. Draws on `IN_USE_ADDRESSES`.
    external_ip: bool = False
    #: Tried when a phase sits SCHEDULED past `placement_timeout_seconds`
    #: (zone capacity exhausted); None disables the fallback.
    fallback_machine_type: str | None = None
    placement_timeout_seconds: int = Field(default=600, gt=0)
    #: Topic each Batch job names for its state changes (`infra/gcpbatch`,
    #: `batch_events_topic`); unset, jobs end only through the reconcile.
    events_topic: str | None = None
    #: Reserve-then-run: probe capacity with a one-VM reservation (~15 s) across
    #: `zones` x [machine_type, fallback] before creating the Batch job.
    reserve_first: bool = False
    zones: list[str] = []
    #: Temporary compatibility gate for catalogs whose runtime facts were indexed.
    require_task_runtime_metadata: bool = False
    #: Ordered candidates (164 R1). Empty derives the single home-region
    #: candidate from `region`/`zones`. The documented multi-region shape
    #: (`DEFAULT_US_PLACEMENTS`, the nine US regions) is opt-in only, built
    #: into `GE_GCPBATCH__PLACEMENTS` JSON once that estate's per-region
    #: Terraform subnets exist -- never a silent default (R4/R5).
    placements: list[PlacementCandidate] = []
    #: Hard per-phase placement ceiling across every candidate; never reset (R6).
    placement_total_seconds: int = Field(default=1800, gt=0)
    #: How long an attempt may sit behind the project's own quota before it
    #: fails as capacity_unavailable (queueing, not absent capacity).
    quota_hold_total_seconds: int = Field(default=4 * 3600, gt=0)
    #: Reserved for U15; parsed only in Phase A (R22).
    capacity_retry_delay_seconds: int = Field(default=900, gt=0)
    #: Reserved for U14; parsed only in Phase A (R23).
    cancel_stuck_seconds: int = Field(default=3600, gt=0)
    runner_service_account: str | None = None
    #: The in-VM runner image as a registry tag (resolved to its digest at
    #: every launch) or an explicit digest (principal ruling, 2026-09-03).
    runner_image: str | None = None
    #: Our build of Harbor's egress-control sidecar, staged on every VM under
    #: Harbor's content-addressed name so a no-network verifier never builds it.
    egress_sidecar_image: str | None = None
    #: Artifact Registry host the VM authenticates to before pulling images.
    registry_host: str | None = None
    #: Set both to pin the job to the private subnet with no external IP,
    #: independent of what the instance template says.
    network: str | None = None
    subnetwork: str | None = None
    #: The platform worker account (`ge-batch-worker@...`), impersonated from this
    #: host's identity; no key exists (OQ4). Platform-owned: never a contributor row.
    worker_service_account: str | None = None
    machine_type: str = "e2-standard-4"
    #: Batch `maxRunDuration` per phase: the hard floor under every cleanup path.
    max_run_seconds: int = 4 * 3600
    #: Batch jobs are kept this long after terminal state for evidence, then
    #: the reconciler deletes them.
    job_retention_seconds: int = 7 * 24 * 3600

    _REQUIRED = (
        "project",
        "region",
        "bucket",
        "runner_service_account",
        "runner_image",
        "worker_service_account",
    )

    def machine_type_candidates(self, first: str) -> list[str]:
        out = [first]
        if self.fallback_machine_type and self.fallback_machine_type != first:
            out.append(self.fallback_machine_type)
        return out

    def for_shapes(self, shapes: list[str]) -> GcpBatchSettings:
        """These candidates trying only `shapes`, in order, with no fallback type."""
        return self.model_copy(
            update={
                "machine_type": shapes[0],
                "fallback_machine_type": None,
                "placements": [
                    c.model_copy(update={"machine_types": list(shapes)})
                    for c in self.placements
                ],
            }
        )

    def boot_image_for(self, dataset: str | None) -> str:
        if dataset and dataset in self.dataset_boot_images:
            return self.dataset_boot_images[dataset]
        return self.boot_image

    def missing(self) -> list[str]:
        """Setting names still unset, spelled as their environment variables."""
        return [
            f"GE_GCPBATCH__{name.upper()}"
            for name in self._REQUIRED
            if not (getattr(self, name) or "").strip()
        ]

    @field_validator("provisioning_model")
    @classmethod
    def provisioning_model_is_known(cls, value: str) -> str:
        """Normalised once here; Batch and the quota metric both read the upper form."""
        upper = value.strip().upper()
        if upper not in {"STANDARD", "SPOT"}:
            raise ValueError("gcpbatch provisioning_model must be STANDARD or SPOT")
        return upper

    @field_validator("runner_image", "egress_sidecar_image")
    @classmethod
    def runner_image_names_a_tag_or_digest(cls, value: str | None) -> str | None:
        """A registry tag (resolved to its digest at every launch) or an explicit
        digest; never a bare repository (principal ruling, 2026-09-03)."""
        if value is None:
            return value
        if "@sha256:" in value:
            return value
        repository, sep, tag = value.rpartition(":")
        if not sep or "/" in tag or not repository or not tag:
            raise ValueError(
                "gcpbatch image settings must be <repository>:<tag> or "
                "<repository>@sha256:<digest>"
            )
        return value

    @model_validator(mode="after")
    def derive_placements(self) -> GcpBatchSettings:
        if self.placements:
            return self._remote_candidates_name_their_subnetwork()
        if self.region is None:
            # `missing()` refuses submission without a region; nothing to derive yet.
            return self
        machine_types = self.machine_type_candidates(self.machine_type)
        zones = self.zones or list(DEFAULT_US_ZONES.get(self.region, ()))
        self.placements = [
            PlacementCandidate(
                region=self.region,
                zones=zones,
                subnetwork=self.subnetwork,
                machine_types=machine_types,
            )
        ]
        return self

    def _remote_candidates_name_their_subnetwork(self) -> GcpBatchSettings:
        """The home subnetwork exists in the home region only (Devin r10); a region
        appears once so a stored decision's region names exactly one candidate."""
        regions = [c.region for c in self.placements]
        duplicates = sorted({r for r in regions if regions.count(r) > 1})
        if duplicates:
            raise ValueError(
                "gcpbatch placement candidates must name each region once: "
                f"{duplicates}"
            )
        if not self.subnetwork:
            return self
        missing = [
            c.region
            for c in self.placements
            if c.region != self.region and not c.subnetwork
        ]
        if missing:
            raise ValueError(
                "gcpbatch placement candidates outside the home region must name "
                f"their subnetwork when GE_GCPBATCH__SUBNETWORK is set: {missing}"
            )
        return self


#: One rule for the relay host, shared with the connector renderer that has to
#: agree with it; `ge_core.relay` imports nothing from the models (cycle-free).
_HOSTNAME = re.compile(RELAY_HOST_PATTERN)


class RelaySettings(BaseModel):
    """The platform relay users' connectors dial (ticket 144, ADR-0006).

    `public_host` unset disables relay endpoints; assigned ports stay internal.
    """

    public_host: str | None = None
    public_port: int = 7000
    internal_host: str = "127.0.0.1"
    #: Inclusive TCP range the allocator hands out, `first-last`.
    port_range: str = "20000-20999"
    #: Operator secret frps carries as the LAST PATH SEGMENT of the plugin URL
    #: (`/relay/plugin/<token>`); frps sends no auth header, so there is none.
    plugin_token: str | None = None
    #: CA bundle the connector pins as `transport.tls.trustedCaFile`; the API
    #: refuses relay registration while it is unset (review B2).
    tls_ca_file: Path | None = None

    @field_validator("public_host")
    @classmethod
    def public_host_is_bare(cls, value: str | None) -> str | None:
        if value is None:
            return None
        host = value.strip().casefold()
        if not _HOSTNAME.fullmatch(host):
            raise ValueError("relay public_host must be a bare hostname or address")
        return host

    @field_validator("port_range")
    @classmethod
    def port_range_parses(cls, value: str) -> str:
        first, sep, last = value.strip().partition("-")
        if not sep or not first.isdigit() or not last.isdigit():
            raise ValueError("relay port_range must look like 20000-20999")
        if not 1024 < int(first) <= int(last) <= 65535:
            raise ValueError("relay port_range must be ordered within 1025-65535")
        return value.strip()

    @field_validator("public_port")
    @classmethod
    def public_port_bounded(cls, value: int) -> int:
        if not 0 < value <= 65535:
            raise ValueError("relay public_port must be within 1-65535")
        return value

    @property
    def enabled(self) -> bool:
        return self.public_host is not None


_KMS_KEY = re.compile(r"projects/[^/]+/locations/[^/]+/keyRings/[^/]+/cryptoKeys/[^/]+")


class SecretsSettings(BaseModel):
    backend: SecretsBackend = SecretsBackend.FILE
    #: Ask the provider whether a credential still works before a run spends a VM.
    live_probe: bool = True
    #: Unset means "under `data_dir`" -- read it through `Settings.secrets_root`
    #: so moving `data_dir` moves the secret tree with it.
    root: Path | None = None
    #: Salt for `ge_core.scrubber.fingerprint`. Stored fingerprints are how a
    #: duplicate registration is detected and how a past trial names its
    #: credential, so **changing this invalidates every stored fingerprint** --
    #: existing credentials keep working, but their fingerprints stop matching
    #: newly computed ones and duplicate detection silently stops detecting.
    #:
    #: The default is a fixed dev value rather than a random one per process,
    #: because a random salt would make fingerprints differ across restarts and
    #: turn "is this the same key?" into a coin flip on a laptop. Set it in any
    #: deployment; it is not a secret in the credential sense (a fingerprint is
    #: not reversible with it) but it is not public either.
    fingerprint_salt: str = "ge-local-dev-fingerprint-salt"
    #: `kms` only: the Cloud KMS key resource name and the bucket holding ciphertext.
    kms_key: str | None = None
    vault_bucket: str | None = None
    #: The vault's owner before there is auth (D2). One main user, per the
    #: pulled-forward scope of ticket 101 -- the `dev_default_user_id` above is
    #: the request-path equivalent, and these agree by default so the CLI
    #: import and the web settings page address the same person.
    default_user_id: str = "dev-contributor"

    @model_validator(mode="after")
    def kms_requires_key_and_bucket(self) -> SecretsSettings:
        if self.backend is SecretsBackend.KMS and not (
            self.kms_key and self.vault_bucket
        ):
            raise ValueError(
                "the kms secrets backend requires kms_key and vault_bucket"
            )
        if self.backend is SecretsBackend.KMS and not _KMS_KEY.fullmatch(
            self.kms_key or ""
        ):
            raise ValueError(
                "kms_key must be projects/<p>/locations/<l>/keyRings/<r>/cryptoKeys/<k>"
            )
        return self

    @property
    def kms_project(self) -> str:
        """The project named in `kms_key` (`projects/<p>/locations/...`)."""
        return (self.kms_key or "").split("/")[1]


def _is_loopback(host: str) -> bool:
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class RunnerCloudBuildSettings(BaseModel):
    """Trusted submission settings for fresh managed runner-build workers."""

    project: str = Field(pattern=r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
    location: str = Field(pattern=r"^[a-z][a-z0-9-]+$")
    source_bucket: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]$")
    toolchain_image: str = Field(
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]+@sha256:[0-9a-f]{64}$"
    )
    service_account: str = Field(pattern=SERVICE_ACCOUNT_EMAIL_PATTERN)
    controller_service_account: str | None = Field(
        default=None, pattern=SERVICE_ACCOUNT_EMAIL_PATTERN
    )
    events_subscription_prefix: str | None = Field(
        default=None, pattern=r"^[A-Za-z][A-Za-z0-9._~-]{2,180}$"
    )
    timeout_seconds: int = Field(default=1500, ge=60, le=1500)
    queue_seconds: int = Field(default=120, ge=1, le=120)
    # Daily spend ceilings are opt-in so needed runner replacements are not blocked.
    # The global slot and build timeout bound concurrency and duration, not daily spend.
    max_builds_per_day: int | None = Field(default=None, ge=1, le=100)
    max_reserved_runtime_seconds_per_day: int | None = Field(
        default=None, ge=60, le=150000
    )

    @model_validator(mode="after")
    def _identities_are_distinct(self) -> RunnerCloudBuildSettings:
        """Explicit build and controller identities must remain separate."""
        if self.controller_service_account == self.service_account:
            raise ValueError(
                "controller service account must differ from build service account"
            )
        return self

    @model_validator(mode="after")
    def _runtime_allows_one_build(self) -> RunnerCloudBuildSettings:
        """Every enabled daily allowance must admit at least one full build."""
        if (
            self.max_reserved_runtime_seconds_per_day is not None
            and self.max_reserved_runtime_seconds_per_day < self.timeout_seconds
        ):
            raise ValueError("daily reserved runtime must allow at least one build")
        return self


class RunnerPublicationSettings(BaseModel):
    """Runtime verification trust and the build worker's separate signing key."""

    public_key_file: Path | None = None
    signing_key_file: Path | None = None
    admission_public_key_file: Path | None = None
    admission_signing_key_file: Path | None = None
    temporal: TemporalSettings | None = None
    cloud_build: RunnerCloudBuildSettings | None = None
    build_work_dir: Path | None = None


def _default_generation_allowed_hosts() -> list[str]:
    """Copy the shared creator egress registry for each settings instance."""
    from ge_core.plugins.skill2env.contracts import DEFAULT_GENERATION_HOSTS

    return list(DEFAULT_GENERATION_HOSTS)


def _default_build_allowed_hosts() -> list[str]:
    """Combine shared Docker Hub transport hosts with package-manager egress."""
    from ge_core.harbor.source_network import registry_fetch_policy

    docker_hub = registry_fetch_policy({"docker_hub": "docker.io/library/python"})
    return [
        *docker_hub.allowed_hosts,
        "deb.debian.org",
        "security.debian.org",
        "archive.ubuntu.com",
        "security.ubuntu.com",
        "pypi.org",
        "files.pythonhosted.org",
        "registry.npmjs.org",
        "snapshot.debian.org",
    ]


class Skill2EnvSettings(BaseModel):
    """Operator-controlled isolation and resource limits for private conversion VMs."""

    enabled: bool = False
    backend: Literal["gcpbatch", "docker"] = "gcpbatch"
    generator_image: str | None = None
    validation_image: str | None = None
    codex_image: str | None = None
    generation_service_account: str | None = Field(
        default=None, pattern=SERVICE_ACCOUNT_EMAIL_PATTERN
    )
    validation_service_account: str | None = Field(
        default=None, pattern=SERVICE_ACCOUNT_EMAIL_PATTERN
    )
    isolation_policy_version: str | None = "1"
    machine_type: str = "n2-custom-8-16384"
    cpus: int = Field(default=8, ge=1, le=32)
    memory_mb: int = Field(default=16384, ge=1024, le=131072)
    max_run_seconds: int = Field(default=86400, ge=60, le=86400)
    max_parallel_workers: int = Field(default=4, ge=1, le=4)
    generation_allowed_hosts: list[str] = Field(
        default_factory=_default_generation_allowed_hosts
    )

    build_allowed_hosts: list[str] = Field(default_factory=_default_build_allowed_hosts)

    def missing(
        self,
        *,
        egress_sidecar_image: str | None = None,
        runner_image: str | None = None,
        runner_service_account: str | None = None,
    ) -> list[str]:
        """Explain incomplete deployment authority before admitting any conversion."""
        from ge_core.harbor.image_sources import ImageSourceError
        from ge_core.harbor.source_network import build_network_policy
        from ge_core.plugins.skill2env.contracts import (
            CREATOR_MEMORY_RESERVE_MB,
            VALIDATION_CPUS,
            VALIDATION_MEMORY_MB,
            creator_memory_limit_mb,
        )

        missing = []
        if not self.enabled:
            missing.append("enabled")
        for name in ("generation_allowed_hosts", "build_allowed_hosts"):
            hosts = getattr(self, name)
            try:
                build_network_policy(
                    {"mode": "allowlist" if hosts else "none", "allowed_hosts": hosts}
                )
            except ImageSourceError:
                missing.append(name)
        if self.backend == "docker":
            if not egress_sidecar_image or not re.fullmatch(
                r"[^\s]+@sha256:[a-f0-9]{64}", egress_sidecar_image
            ):
                missing.append("egress_sidecar_image")
            if self.codex_image and not re.fullmatch(
                r"(?:[^\s]+@)?sha256:[a-f0-9]{64}", self.codex_image
            ):
                missing.append("codex_image")
            if self.isolation_policy_version != "1":
                missing.append("isolation_policy_version")
            return missing
        try:
            vcpus = machine_vcpus(self.machine_type)
            memory_mb = machine_memory_mb(self.machine_type)
        except ValueError:
            missing.append("machine_type")
        else:
            if max(self.cpus, VALIDATION_CPUS) > vcpus:
                missing.append("cpus")
            if (
                max(self.memory_mb, VALIDATION_MEMORY_MB + CREATOR_MEMORY_RESERVE_MB)
                > memory_mb
            ):
                missing.append("memory_mb")
        try:
            creator_memory_limit_mb(self.memory_mb, self.max_parallel_workers)
        except ValueError:
            missing.append("creator_memory")
        for name in ("generator_image", "validation_image", "codex_image"):
            value = getattr(self, name)
            if name == "codex_image" and not value:
                continue
            if name != "codex_image" and not value and runner_image:
                continue
            if not value or not re.fullmatch(r"[^\s]+@sha256:[a-f0-9]{64}", value):
                missing.append(name)
        for name in ("generation_service_account", "validation_service_account"):
            if not getattr(self, name) and not runner_service_account:
                missing.append(name)
        if self.isolation_policy_version != "1":
            missing.append("isolation_policy_version")
        return missing


class Settings(BaseSettings):
    """The whole configuration surface.

    Read it once through `get_settings()`; pass `Settings` explicitly into
    anything that needs it. Modules that reach for the global at import time
    cannot be tested against a second configuration.
    """

    model_config = SettingsConfigDict(
        env_prefix="GE_",
        env_nested_delimiter="__",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    environment_name: str = "local"  # "local" | "staging" | "prod", for logging
    #: Which job rows this stack's dispatcher and sweeps own; unset is
    #: `environment_name`. Two stacks sharing one database need different names.
    deployment_name: str | None = Field(default=None, min_length=1)
    data_dir: Path = Field(default_factory=_default_data_dir)
    storage: StorageSettings = Field(default_factory=StorageSettings)
    identity: IdentitySettings = Field(default_factory=IdentitySettings)
    runner: RunnerSettings = Field(default_factory=RunnerSettings)
    runner_publication: RunnerPublicationSettings = Field(
        default_factory=RunnerPublicationSettings
    )
    queue: QueueSettings = Field(default_factory=QueueSettings)
    temporal: TemporalSettings = Field(default_factory=TemporalSettings)
    meter: MeterSettings = Field(default_factory=MeterSettings)
    registry: RegistrySettings = Field(default_factory=RegistrySettings)
    secrets: SecretsSettings = Field(default_factory=SecretsSettings)
    gcpbatch: GcpBatchSettings = Field(default_factory=GcpBatchSettings)
    skill2env: Skill2EnvSettings = Field(default_factory=Skill2EnvSettings)
    relay: RelaySettings = Field(default_factory=RelaySettings)
    #: Operator authority only. ``None`` reads the default from the exactly
    #: pinned Harbor provider declaration when the gateway is built.
    openrouter_base_url: str | None = None
    #: Dark until OKF GW-05's LiteLLM recovery and encryption restore gates
    #: have live evidence. API and worker share this kill switch so disabling
    #: it hides discovery, refuses new custody/admission and prevents new route
    #: activation while existing route cleanup remains available.
    cheaperinference_byok_enabled: bool = False
    #: Hidden until switched on: the harness version picker and launch-time freeze.
    harness_versions_enabled: bool = False
    #: How many of a harness's newest live releases the picker lists.
    harness_version_window: int = Field(default=10, ge=1, le=100)
    #: Hidden until switched on: the worker's listing sweep runs vendor CLIs for
    #: users' model lists. On the main VM only; laptops read the same rows.
    cli_model_listing_enabled: bool = False

    @field_validator("openrouter_base_url")
    @classmethod
    def validate_openrouter_base_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urlsplit(value)
        path = unquote(parsed.path)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or path in {"", "/"}
            or "\\" in path
            or "//" in path
            or any(part in {".", ".."} for part in path.split("/"))
        ):
            raise ValueError(
                "OpenRouter base URL must be an HTTPS origin with a fixed API path"
            )
        try:
            address = ipaddress.ip_address(parsed.hostname)
        except ValueError:
            return value.rstrip("/")
        if not address.is_global:
            raise ValueError("OpenRouter base URL literal must be globally routable")
        return value.rstrip("/")

    @model_validator(mode="after")
    def dev_header_is_local_only(self) -> Settings:
        if (
            not self.is_local_environment
            and self.identity.backend is IdentityBackend.DEV_HEADER
        ):
            raise ValueError("dev_header identity is local-only")
        return self

    @model_validator(mode="after")
    def local_temporal_is_loopback(self) -> Settings:
        """D6: a local stack never reaches the hosted server, so its dispatcher,
        sweeps and workflows can never act on production's namespace."""
        host = self.temporal.endpoint.rpartition(":")[0].strip("[]").casefold()
        if self.is_local_environment and not _is_loopback(host):
            raise ValueError(
                f"GE_TEMPORAL__ENDPOINT={self.temporal.endpoint} is not loopback: "
                "a local stack uses the local server "
                "(`mise run temporal`, localhost:7233)"
            )
        return self

    @property
    def is_local_environment(self) -> bool:
        """The laptop stack, where every identity is a dev fixture of the owner's."""
        return self.environment_name.casefold() == "local"

    def skill2env_missing(self) -> list[str]:
        """Share conversion readiness between owner admission and execution hosts."""
        missing = self.skill2env.missing(
            egress_sidecar_image=self.gcpbatch.egress_sidecar_image,
            runner_image=self.gcpbatch.runner_image,
            runner_service_account=self.gcpbatch.runner_service_account,
        )
        if self.skill2env.backend == "gcpbatch":
            missing.extend(self.gcpbatch.missing())
            if self.storage.backend is not StorageBackend.GCS:
                missing.append("GCS task storage")
            if not self.gcpbatch.egress_sidecar_image:
                missing.append("trusted egress sidecar image")
            if not self.gcpbatch.network or not self.gcpbatch.subnetwork:
                missing.append("private Batch network/subnetwork")
            for label, image in (
                ("egress sidecar", self.gcpbatch.egress_sidecar_image),
                ("Codex image", self.skill2env.codex_image),
            ):
                host = (image or "").split("/", 1)[0]
                if (
                    host.endswith("-docker.pkg.dev")
                    and self.gcpbatch.registry_host != host
                ):
                    missing.append(f"{label} matching registry host")
        elif self.skill2env.backend == "docker":
            # Match the local runner's exact environment boundary, including intake.
            if self.environment_name != "local":
                missing.append("local development environment")
            if self.storage.backend is not StorageBackend.LOCAL:
                missing.append("local task storage")
        return missing

    def skill2env_service_account(
        self, phase: Literal["generation", "validation"]
    ) -> str | None:
        """Use the ordinary runner identity unless the operator overrides a phase."""
        return (
            getattr(self.skill2env, f"{phase}_service_account")
            or self.gcpbatch.runner_service_account
        )

    @property
    def deployment(self) -> str:
        """The name stamped on this stack's job rows (`job_submissions.deployment`)."""
        return self.deployment_name or self.environment_name

    @property
    def job_temporal(self) -> TemporalSettings:
        """`temporal` with its job queues and dispatcher id scoped to `deployment`."""
        return self.temporal.for_deployment(self.deployment)

    @property
    def secrets_root(self) -> Path:
        """Where credential material lives. Never inside `storage_root`.

        Kept out of the blob store on purpose: `storage_root` is
        content-addressed, servable, and safe to hand to a bundle
        materialiser. Secrets are none of those things, and a single
        misconfigured static route over a shared root is the whole distance
        between the two.
        """
        return self.secrets.root or self.data_dir / "secrets"

    @property
    def storage_root(self) -> Path:
        return self.storage.root or self.data_dir / "blobs"

    @property
    def runner_work_dir(self) -> Path:
        return self.runner.work_dir or self.data_dir / "runs"

    @property
    def runner_build_work_dir(self) -> Path:
        """Build snapshots follow data_dir unless explicitly overridden."""
        return self.runner_publication.build_work_dir or self.data_dir / "runner-builds"

    @property
    def cli_home_root(self) -> Path:
        """Where each vendor CLI call gets its own home; they hold sign-in material,
        so they live with the secrets and never in the OS temp directory."""
        return self.secrets_root / "cli-homes"

    @property
    def bundle_root(self) -> Path:
        """Where bundles are materialised for a runner to read.

        Distinct from `storage_root`, which is the content-addressed store and
        holds tarballs or per-file blobs -- neither of which `harbor run` can
        be pointed at. A run needs a real directory tree, so one is rebuilt
        here from the store, keyed by the bundle's `archive_digest`.

        Content-addressed, so it is a cache rather than state: the digest names
        the bytes, an existing directory is therefore already correct, and
        deleting the whole tree costs a re-materialisation and nothing else.
        """
        return self.data_dir / "bundles"

    @property
    def is_local(self) -> bool:
        """True when every port is on its local implementation.

        Useful as an assertion in dev-only code paths: if this is False, the
        dev-header identity provider must not be in play.
        """
        return (
            self.storage.backend is StorageBackend.LOCAL
            and self.identity.backend is IdentityBackend.DEV_HEADER
            and self.runner.environment is RunnerEnvironment.DOCKER
            and self.queue.backend is QueueBackend.MEMORY
            and self.meter.backend is MeterBackend.NOOP
            and self.secrets.backend is SecretsBackend.FILE
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide settings. Cached; call `get_settings.cache_clear()` in tests."""
    return Settings()
