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

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import google.auth
from google.auth.credentials import Credentials
from google.auth.transport.requests import AuthorizedSession

from ge_cloud_run_identity import CloudRunIdentityTokenProvider
from ge_core.adapters._vault_auth import coalesce_vault_gce_refresh
from ge_core.adapters.api_key_identity import ApiKeyIdentity
from ge_core.adapters.dev_identity import DevHeaderIdentity
from ge_core.adapters.direct_openrouter_gateway import DirectOpenRouterGateway
from ge_core.adapters.gcp_batch_runner import GcpBatchClients, GcpBatchRunner
from ge_core.adapters.gcs_storage import GcsStorage
from ge_core.adapters.kms_secrets import KmsSecretStore
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.litellm_route_lifecycle import LiteLlmRouteLifecycle
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.adapters.memory_queue import InMemoryQueue
from ge_core.adapters.noop_meter import NoopCostMeter
from ge_core.config import (
    IdentityBackend,
    MeterBackend,
    QueueBackend,
    RunnerEnvironment,
    SecretsBackend,
    Settings,
    StorageBackend,
    get_settings,
)
from ge_core.gcp_batch.manifest import CasLocation
from ge_core.gcs_http import gcs_client
from ge_core.ports.gateway_route import GatewayRouteLifecycle
from ge_core.ports.identity import ApiKeyAuthenticator, IdentityProvider
from ge_core.ports.meter import CostMeter
from ge_core.ports.model_gateway import ModelGateway
from ge_core.ports.queue import JobQueue
from ge_core.ports.runner import JobRunner
from ge_core.ports.runner_state import HandleStore, UnconfiguredHandleStore
from ge_core.ports.secrets import (
    EnumerableSecretStore,
    ReservedSecretStore,
    SecretStore,
)
from ge_core.ports.storage import ObjectStorage


def _not_built(port: str, setting: str, value: object) -> NotImplementedError:
    return NotImplementedError(
        f"{port} backend {value!r} is not implemented yet (set via {setting})"
    )


def build_object_storage(settings: Settings) -> ObjectStorage:
    """The object store the settings name: GCS, or a local directory store."""
    match settings.storage.backend:
        case StorageBackend.LOCAL:
            return LocalFileStorage(
                settings.storage_root,
                upload_concurrency=settings.storage.upload_concurrency,
            )
        case StorageBackend.GCS:
            assert settings.storage.bucket is not None
            assert settings.storage.project is not None
            assert settings.storage.signing_service_account is not None
            return GcsStorage(
                settings.storage.bucket,
                project=settings.storage.project,
                signing_service_account=settings.storage.signing_service_account,
                http_pool_size=settings.storage.http_pool_size,
                upload_concurrency=settings.storage.upload_concurrency,
                upload_chunk_bytes=settings.storage.upload_chunk_bytes,
            )


def build_identity_provider(
    settings: Settings,
    api_keys: ApiKeyAuthenticator | None = None,
    *,
    oidc_provider: IdentityProvider | None = None,
) -> IdentityProvider:
    """Keep durable keys in front of the OIDC provider the build supplies."""
    match settings.identity.backend:
        case IdentityBackend.DEV_HEADER:
            # `dev_identity.py` owns its own guessable local key scheme
            # (SPEC D2); durable keys are an OIDC-backend concern (402).
            return DevHeaderIdentity(settings.identity)
        case IdentityBackend.OIDC:
            if oidc_provider is None:
                # OIDC never started without a token check; falling back to dev
                # headers here would accept a user id from anyone.
                raise ValueError("OIDC requires a build that signs people in")
            if api_keys is None:
                return oidc_provider
            return ApiKeyIdentity(
                oidc_provider, api_keys, settings.identity.api_key_prefix
            )


def build_job_runner(settings: Settings) -> JobRunner:
    """Build Harbor with the configured environment and source registry grants."""
    return LocalHarborRunner(
        settings.runner_work_dir,
        harbor_bin=settings.runner.harbor_bin,
        environment=settings.runner.environment.value,
        n_concurrent_trials=settings.runner.n_concurrent_trials,
        central_repository=settings.runner.central_repository,
        source_build_registry_hosts=sorted(
            {
                prefix.split("/", 1)[0]
                for prefix in settings.runner.source_image_mirrors.values()
            }
        ),
    )


async def gcp_worker_credentials(settings: Settings) -> Any:
    """The Batch worker account, impersonated from this host's identity (no key)."""
    from ge_core.gcp_batch.credentials import worker_credentials

    account = settings.gcpbatch.worker_service_account
    if not account:
        raise ValueError("GE_GCPBATCH__WORKER_SERVICE_ACCOUNT is not configured")
    return await asyncio.to_thread(worker_credentials, account)


def build_gcp_batch_runner(
    settings: Settings,
    *,
    handles: HandleStore | None = None,
) -> GcpBatchRunner | None:
    """The `gcpbatch` lane, or None when the estate names are not configured.

    Google clients are built lazily on first use as the impersonated worker
    account, so constructing `Services` stays credential-free.
    """
    batch = settings.gcpbatch
    if batch.missing():
        return None
    assert batch.project and batch.region and batch.bucket
    project, region, bucket = batch.project, batch.region, batch.bucket
    task_cas = (
        CasLocation(bucket=settings.storage.bucket, project=settings.storage.project)
        if settings.storage.backend is StorageBackend.GCS
        and settings.storage.bucket
        and settings.storage.project
        else None
    )
    worker = batch.worker_service_account
    assert worker is not None

    async def clients() -> GcpBatchClients:
        from ge_core.gcp_batch.client import (
            GoogleBatchClient,
            GoogleReservationClient,
            GoogleSecretClient,
        )
        from ge_core.gcp_batch.objects import GcsNamedObjectStore
        from ge_core.gcp_batch.placement import GoogleCapacityClient
        from ge_core.gcp_batch.registry import RegistryImageResolver

        credentials = await gcp_worker_credentials(settings)
        batch_client = GoogleBatchClient(
            project=project, region=region, credentials=credentials
        )
        secret_client = GoogleSecretClient(
            project=project, credentials=credentials, worker_email=worker
        )
        named = GcsNamedObjectStore(
            bucket,
            project=project,
            client=gcs_client(
                credentials=credentials,
                project=project,
                http_pool_size=settings.storage.http_pool_size,
            ),
        )
        # U9: new jobs' trees and wheels go to the shared CAS the VM reads tasks from.
        tree_cas = (
            GcsStorage(
                task_cas.bucket,
                project=task_cas.project,
                client=gcs_client(
                    credentials=credentials,
                    project=task_cas.project,
                    http_pool_size=settings.storage.http_pool_size,
                ),
                credentials=credentials,
                http_pool_size=settings.storage.http_pool_size,
            )
            if task_cas is not None
            else None
        )
        reservations = (
            GoogleReservationClient(project=project, credentials=credentials)
            if batch.reserve_first
            else None
        )

        capacity = GoogleCapacityClient(project=project, credentials=credentials)
        images = RegistryImageResolver(credentials=credentials)

        async def release_pause_reservation(name: str) -> bool:
            """Inspect and delete one Pause hold when reserve-first is disabled."""
            client = GoogleReservationClient(project=project, credentials=credentials)
            try:
                hold = await client.find(name)
                if hold is None:
                    return False
                await client.release(name, zone=hold.zone)
                return True
            finally:
                await client.close()

        async def close() -> None:
            results = await asyncio.gather(
                batch_client.close(),
                secret_client.close(),
                named.close(),
                *(tree_cas.close(),) if tree_cas is not None else (),
                capacity.close(),
                *(reservations.close(),) if reservations is not None else (),
                return_exceptions=True,
            )
            failures = [result for result in results if isinstance(result, Exception)]
            if failures:
                raise ExceptionGroup("closing GCP clients failed", failures)

        return GcpBatchClients(
            batch=batch_client,
            secrets=secret_client,
            named=named,
            tree_cas=tree_cas,
            reservations=reservations,
            capacity=capacity,
            images=images,
            close=close,
            release_pause_reservation=release_pause_reservation,
        )

    return GcpBatchRunner(
        settings.runner_work_dir / "gcpbatch",
        settings=batch,
        task_cas=task_cas,
        clients=clients,
        handles=handles or UnconfiguredHandleStore(),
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


def _vault_credentials(project: str) -> Credentials:
    """Read ADC scoped and billed to the vault project."""
    credentials, _ = google.auth.default(
        scopes=("https://www.googleapis.com/auth/cloud-platform",),
        quota_project_id=project,
    )
    return credentials


def build_secret_store(settings: Settings) -> EnumerableSecretStore:
    """Where credential plaintext lives (SPEC 8.4j, R14): mode-0600 files on this
    host, or KMS-encrypted objects in the vault bucket."""
    match settings.secrets.backend:
        case SecretsBackend.FILE:
            return LocalFileSecretStore(settings.secrets_root)
        case SecretsBackend.KMS:
            from ge_core.gcp_batch.objects import GcsNamedObjectStore
            from ge_core.google_http import GoogleHTTPAdapter

            vault = settings.secrets
            project = vault.kms_project
            pool_size = settings.storage.http_pool_size
            kms = AuthorizedSession(_vault_credentials(project))
            kms.mount("https://", GoogleHTTPAdapter(pool_maxsize=pool_size))
            gcs = gcs_client(
                credentials=_vault_credentials(project),
                project=project,
                http_pool_size=pool_size,
            )
            coalesce_vault_gce_refresh(kms)
            coalesce_vault_gce_refresh(gcs._http)
            return KmsSecretStore(
                key=str(vault.kms_key),
                objects=GcsNamedObjectStore(
                    str(vault.vault_bucket), project=project, client=gcs
                ),
                session=kms,
            )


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


def build_litellm_gateway(
    settings: Settings, secrets: SecretStore
) -> tuple[LiteLlmProxyClient | None, GatewayRouteLifecycle | None]:
    """The LiteLLM proxy client and route lifecycle the meter settings name, if any."""
    gateway_route_lifecycle = None
    litellm_proxy = None
    if settings.meter.litellm_base_url and settings.meter.litellm_master_key:
        if not isinstance(secrets, ReservedSecretStore):
            raise TypeError("LiteLLM routing requires a reserved secret store")
        identity_token_provider = (
            CloudRunIdentityTokenProvider(
                settings.meter.litellm_identity_token_audience,
                credentials_file=settings.meter.litellm_identity_credentials_file,
            )
            if settings.meter.litellm_identity_token_audience
            else None
        )
        litellm_proxy = LiteLlmProxyClient(
            base_url=settings.meter.litellm_base_url,
            master_key=settings.meter.litellm_master_key,
            runtime_base_url=settings.meter.litellm_runtime_base_url,
            identity_token_provider=identity_token_provider,
        )
        gateway_route_lifecycle = LiteLlmRouteLifecycle(
            proxy=litellm_proxy,
            secrets=secrets,
            retired_proxies=[
                LiteLlmProxyClient(
                    base_url=gateway.base_url,
                    master_key=gateway.master_key,
                    runtime_base_url=gateway.runtime_base_url,
                    identity_token_provider=(
                        CloudRunIdentityTokenProvider(
                            gateway.identity_token_audience,
                            credentials_file=(
                                settings.meter.litellm_identity_credentials_file
                            ),
                        )
                        if gateway.identity_token_audience
                        else None
                    ),
                )
                for gateway in settings.meter.litellm_retired_gateways
            ],
        )
    return litellm_proxy, gateway_route_lifecycle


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
    gateway_route_lifecycle: GatewayRouteLifecycle | None = None
    #: The platform LiteLLM control plane, for endpoint model registration.
    litellm_proxy: LiteLlmProxyClient | None = None
    #: Per-environment runners beyond the default (`gcpbatch` today). A job
    #: whose environment has no row here and is not the default is refused at
    #: claim time with the environment named -- never silently run locally.
    runners: Mapping[str, JobRunner] = field(default_factory=dict)

    def runner_for(self, environment: str) -> JobRunner | None:
        """Resolve the registered runner for one execution environment."""
        if environment in self.runners:
            return self.runners[environment]
        if environment == self.settings.runner.environment.value:
            return self.runner
        return None


def build_services(
    settings: Settings | None = None,
    *,
    api_key_authenticator: ApiKeyAuthenticator | None = None,
    oidc_provider: IdentityProvider | None = None,
    handle_store: HandleStore | None = None,
) -> Services:
    """The adapters *settings* select; remote runner handles go to *handle_store*."""
    resolved = settings or get_settings()
    secrets = build_secret_store(resolved)
    storage = build_object_storage(resolved)
    runners: dict[str, JobRunner] = {}
    gcpbatch = build_gcp_batch_runner(resolved, handles=handle_store)
    if gcpbatch is not None:
        runners[RunnerEnvironment.GCPBATCH.value] = gcpbatch
    litellm_proxy, gateway_route_lifecycle = build_litellm_gateway(resolved, secrets)
    return Services(
        settings=resolved,
        storage=storage,
        identity=build_identity_provider(
            resolved, api_key_authenticator, oidc_provider=oidc_provider
        ),
        runner=build_job_runner(resolved),
        queue=build_job_queue(resolved),
        meter=build_cost_meter(resolved),
        secrets=secrets,
        model_gateway=build_model_gateway(resolved, secrets),
        gateway_route_lifecycle=gateway_route_lifecycle,
        litellm_proxy=litellm_proxy,
        runners=runners,
    )


__all__ = [
    "Services",
    "build_cost_meter",
    "build_gcp_batch_runner",
    "build_identity_provider",
    "build_job_queue",
    "build_job_runner",
    "build_litellm_gateway",
    "build_model_gateway",
    "build_object_storage",
    "build_secret_store",
    "build_services",
]
