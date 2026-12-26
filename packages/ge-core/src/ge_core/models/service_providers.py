"""Service providers: external service credentials, never model or machine access.

A second service provider is a row here, beside `COMPUTE_PROVIDERS`."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from ge_core.models.credential import CredentialKind, CredentialProvider

#: What a credential option reports as `delivery` for a service credential.
SERVICE_DELIVERY = "service"


@dataclass(frozen=True)
class ServiceProvider:
    """One external service a user brings their own API key to."""

    id: str
    credential_provider: CredentialProvider
    credential_kinds: tuple[CredentialKind, ...]
    #: Read-only identity endpoint probed on save and secret replacement.
    identity_url: str


SERVICE_PROVIDERS: Mapping[str, ServiceProvider] = MappingProxyType(
    {
        "linear": ServiceProvider(
            id="linear",
            credential_provider=CredentialProvider.LINEAR,
            credential_kinds=(CredentialKind.API_KEY,),
            identity_url="https://api.linear.app/graphql",
        ),
    }
)


def service_credential_kinds(
    provider: CredentialProvider,
    providers: Iterable[ServiceProvider] | None = None,
) -> frozenset[CredentialKind]:
    """The kinds a service provider accepts; empty for model or compute rows."""
    rows = providers if providers is not None else SERVICE_PROVIDERS.values()
    return frozenset(
        kind
        for row in rows
        if row.credential_provider is provider
        for kind in row.credential_kinds
    )
