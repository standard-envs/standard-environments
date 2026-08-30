"""Concrete port implementations.

Local only, for now. Nothing outside this package may import from here except
`factory`, which is the one place backends are chosen (see `ge_core.ports`).

    LocalFileStorage    ObjectStorage    real sha256, deterministic archives
    DevHeaderIdentity   IdentityProvider trusts a header (D2)
    LocalHarborRunner   JobRunner        `harbor run --env docker`, resumable
    InMemoryQueue       JobQueue         leases, but not durable -- see caveat
    NoopCostMeter       CostMeter        real ceilings, no LiteLLM proxy
    LocalFileSecretStore SecretStore     mode-0600 files, one per secret
"""

from ge_core.adapters.dev_identity import DEFAULT_FIXTURES, DevHeaderIdentity
from ge_core.adapters.direct_openrouter_gateway import DirectOpenRouterGateway
from ge_core.adapters.factory import (
    Services,
    build_cost_meter,
    build_identity_provider,
    build_job_queue,
    build_job_runner,
    build_model_gateway,
    build_object_storage,
    build_secret_store,
    build_services,
)
from ge_core.adapters.gcs_storage import GcsStorage
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.adapters.memory_queue import InMemoryQueue, StaleLease
from ge_core.adapters.noop_meter import NoopCostMeter

__all__ = [
    "DEFAULT_FIXTURES",
    "DevHeaderIdentity",
    "DirectOpenRouterGateway",
    "GcsStorage",
    "InMemoryQueue",
    "LocalFileSecretStore",
    "LocalFileStorage",
    "LocalHarborRunner",
    "LiteLlmProxyClient",
    "NoopCostMeter",
    "Services",
    "StaleLease",
    "build_cost_meter",
    "build_identity_provider",
    "build_job_queue",
    "build_job_runner",
    "build_model_gateway",
    "build_object_storage",
    "build_secret_store",
    "build_services",
]
