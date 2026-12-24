"""Swappable infrastructure ports.

Every port has a local implementation for the POC and a cloud implementation
later. Nothing outside `ge_core.adapters` may import a concrete implementation --
application code depends on these protocols only. That rule is what makes the
local -> GCP move a wiring change instead of a rewrite.

    local (POC)                 cloud (later)
    ---------------------------------------------------
    LocalFileStorage            GcsStorage
    DevHeaderIdentity           (a build that signs people in)
    LocalHarborRunner           GkeHarborRunner
    NoopCostMeter               LiteLlmCostMeter
    InMemoryQueue               CloudTasksQueue
    LocalFileSecretStore        KmsSecretStore
"""

from ge_core.ports.identity import IdentityProvider, Principal
from ge_core.ports.meter import CostMeter, CostRecord, SpendCeiling
from ge_core.ports.model_gateway import ModelGateway
from ge_core.ports.queue import JobQueue, QueuedJob
from ge_core.ports.runner import JobRunner, RunHandle, RunStatus, RuntimeState
from ge_core.ports.secrets import SecretNotFound, SecretStore
from ge_core.ports.storage import ObjectStorage, StoredObject
from ge_core.ports.taxonomy_classifier import TaxonomyClassifier

__all__ = [
    "CostMeter",
    "CostRecord",
    "IdentityProvider",
    "JobQueue",
    "JobRunner",
    "ModelGateway",
    "ObjectStorage",
    "Principal",
    "QueuedJob",
    "RunHandle",
    "RunStatus",
    "RuntimeState",
    "SecretNotFound",
    "SecretStore",
    "SpendCeiling",
    "StoredObject",
    "TaxonomyClassifier",
]
