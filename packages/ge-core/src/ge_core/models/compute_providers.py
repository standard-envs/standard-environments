"""Compute providers: accounts that start a run's machines, never model access.

A second machine provider is a row here, beside `MODEL_PROVIDERS`."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from ge_core.models.credential import CredentialKind, CredentialProvider

#: What a credential option reports as `delivery` for a compute credential.
COMPUTE_DELIVERY = "compute"


@dataclass(frozen=True)
class ComputeProvider:
    """One machine provider a user brings their own account to."""

    id: str
    credential_provider: CredentialProvider
    credential_kinds: tuple[CredentialKind, ...]
    #: An authenticated read that proves the credential: 2xx accepts, 401/403 rejects.
    identity_url: str


COMPUTE_PROVIDERS: Mapping[str, ComputeProvider] = MappingProxyType(
    {
        "huggingface": ComputeProvider(
            id="huggingface",
            credential_provider=CredentialProvider.HUGGINGFACE,
            credential_kinds=(CredentialKind.API_KEY,),
            # Reviewed (PR 763): identity only, on purpose. The recorded token that
            # started Jobs lists no Jobs permission in this response (repo.content.read,
            # repo.write, inference.serverless.write), so it cannot say who may start
            # one; the lane's availability check is where a refusal is learned.
            identity_url="https://huggingface.co/api/whoami-v2",
        ),
    }
)


def compute_credential_kinds(
    provider: CredentialProvider,
    providers: Iterable[ComputeProvider] | None = None,
) -> frozenset[CredentialKind]:
    """The kinds a compute provider's rows accept; empty for a model provider."""
    rows = providers if providers is not None else COMPUTE_PROVIDERS.values()
    return frozenset(
        kind
        for row in rows
        if row.credential_provider is provider
        for kind in row.credential_kinds
    )
