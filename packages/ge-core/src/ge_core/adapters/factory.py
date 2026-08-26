"""The single wiring point.

This is the only module in the codebase that may import a concrete adapter.
Application code takes ports as parameters and never calls these builders in
passing -- a service that constructs its own storage has quietly hard-coded the
backend, and the local/cloud switch stops being a switch.

Unbuilt cloud backends raise `NotImplementedError` naming the setting that
selected them. Failing loudly at wiring time is the point: silently falling
back to the local adapter when `GE_STORAGE__BACKEND=gcs` is set would write a
production bundle to a container's filesystem and lose it on the next deploy.
"""

from __future__ import annotations

from dataclasses import dataclass

from ge_core.adapters.dev_identity import DevHeaderIdentity
from ge_core.adapters.direct_openrouter_gateway import DirectOpenRouterGateway
from ge_core.adapters.gcs_storage import GcsStorage
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.adapters.memory_queue import InMemoryQueue
from ge_core.adapters.noop_meter import NoopCostMeter
from ge_core.config import (
    IdentityBackend,
    MeterBackend,
    QueueBackend,
    SecretsBackend,
    Settings,
    StorageBackend,
    get_settings,
)
from ge_core.ports.identity import IdentityProvider
from ge_core.ports.meter import CostMeter
from ge_core.ports.model_gateway import ModelGateway
from ge_core.ports.queue import JobQueue
from ge_core.ports.runner import JobRunner
from ge_core.ports.secrets import SecretStore
from ge_core.ports.storage import ObjectStorage


def _not_built(port: str, setting: str, value: object) -> NotImplementedError:
    return NotImplementedError(
        f"{port} backend {value!r} is not implemented yet (set via {setting})"
    )


def build_object_storage(settings: Settings) -> ObjectStorage:
    match settings.storage.backend:
        case StorageBackend.LOCAL:
            return LocalFileStorage(settings.storage_root)
        case StorageBackend.GCS:
            assert settings.storage.bucket is not None
            assert settings.storage.project is not None
            assert settings.storage.signing_service_account is not None
            return GcsStorage(
                settings.storage.bucket,
                project=settings.storage.project,
                signing_service_account=settings.storage.signing_service_account,
                upload_concurrency=settings.storage.upload_concurrency,
            )


def build_identity_provider(settings: Settings) -> IdentityProvider:
    match settings.identity.backend:
        case IdentityBackend.DEV_HEADER:
            return DevHeaderIdentity(settings.identity)
        case IdentityBackend.OIDC:
            raise _not_built(
                "identity", "GE_IDENTITY__BACKEND", settings.identity.backend
            )


def build_job_runner(settings: Settings) -> JobRunner:
    """Both environments are the same adapter today.

    `docker` and `gke` differ only in the `--env` value Harbor receives, so
    there is no second class to write until credential plumbing forces one --
    which is exactly the claim D12 makes about the cost of moving to GCP.
    """
    return LocalHarborRunner(
        settings.runner_work_dir,
        harbor_bin=settings.runner.harbor_bin,
        environment=settings.runner.environment.value,
        n_concurrent_trials=settings.runner.n_concurrent_trials,
    )


def build_job_queue(settings: Settings) -> JobQueue:
    match settings.queue.backend:
        case QueueBackend.MEMORY:
            return InMemoryQueue(
                lease_seconds=settings.queue.lease_seconds,
                max_attempts=settings.queue.max_attempts,
            )
        case QueueBackend.CLOUD_TASKS:
            raise _not_built("queue", "GE_QUEUE__BACKEND", settings.queue.backend)


def build_secret_store(settings: Settings) -> SecretStore:
    """Where credential plaintext lives (SPEC 8.4j, R14).

    The `kms` branch raises rather than falling back to files, for the reason
    stated at the top of this module and with extra force here: a deployment
    that asked for KMS and silently got a container's filesystem would write
    every contributor's OAuth token to a disk that vanishes on the next deploy
    -- and would look like it was working right up until it did.
    """
    match settings.secrets.backend:
        case SecretsBackend.FILE:
            return LocalFileSecretStore(settings.secrets_root)
        case SecretsBackend.KMS:
            raise _not_built("secrets", "GE_SECRETS__BACKEND", settings.secrets.backend)


def build_cost_meter(settings: Settings) -> CostMeter:
    match settings.meter.backend:
        case MeterBackend.NOOP:
            return NoopCostMeter(settings.meter)
        case MeterBackend.LITELLM:
            raise _not_built("meter", "GE_METER__BACKEND", settings.meter.backend)


def build_model_gateway(settings: Settings, secrets: SecretStore) -> ModelGateway:
    # A ``None`` endpoint is resolved lazily from pinned Harbor only after a
    # request has passed credential authorization. API startup remains Harbor-free.
    return DirectOpenRouterGateway(
        secret_store=secrets, base_url=settings.openrouter_base_url
    )


@dataclass(frozen=True, slots=True)
class Services:
    """Every port, built once.

    Held as a frozen container passed into request handlers and workers rather
    than reached for as a global, so a test can run against a second
    configuration without unpicking module state.
    """

    settings: Settings
    storage: ObjectStorage
    identity: IdentityProvider
    runner: JobRunner
    queue: JobQueue
    meter: CostMeter
    secrets: SecretStore
    model_gateway: ModelGateway


def build_services(settings: Settings | None = None) -> Services:
    resolved = settings or get_settings()
    secrets = build_secret_store(resolved)
    return Services(
        settings=resolved,
        storage=build_object_storage(resolved),
        identity=build_identity_provider(resolved),
        runner=build_job_runner(resolved),
        queue=build_job_queue(resolved),
        meter=build_cost_meter(resolved),
        secrets=secrets,
        model_gateway=build_model_gateway(resolved, secrets),
    )


__all__ = [
    "Services",
    "build_cost_meter",
    "build_identity_provider",
    "build_job_queue",
    "build_job_runner",
    "build_model_gateway",
    "build_object_storage",
    "build_secret_store",
    "build_services",
]
