"""Live credential probes: one cheap authenticated read per provider/kind.

Row health (`health_of`) cannot see a token the provider revoked out of band;
the probe asks the provider before a run spends a VM on the answer."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum

import httpx

from ge_cli_core.models.model_providers import (
    MODEL_PROVIDERS,
    DeliveryMode,
    ModelProvider,
)
from ge_core.models.compute_providers import COMPUTE_PROVIDERS, ComputeProvider
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialShapeRejected,
)
from ge_core.models.service_providers import SERVICE_PROVIDERS, ServiceProvider

ANTHROPIC_MODELS_URL = "https://api.anthropic.com/v1/models?limit=1"
ANTHROPIC_VERSION = "2023-06-01"
ANTHROPIC_OAUTH_BETA = "oauth-2025-04-20"
LINEAR_VIEWER_QUERY = "query ViewerIdentity { viewer { id } }"
PROBE_TIMEOUT_SECONDS = 10.0


class ProbeVerdict(StrEnum):
    ACCEPTED = "accepted"
    #: The provider answered 401/403: the material is dead, not the network.
    REJECTED = "rejected"
    #: Network or provider trouble; says nothing about the credential.
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class ProbeResult:
    verdict: ProbeVerdict
    detail: str


Probe = Callable[[str, httpx.AsyncClient], Awaitable[ProbeResult]]


def _verdict_for(response: httpx.Response) -> ProbeResult:
    if response.status_code in (401, 403):
        return ProbeResult(
            ProbeVerdict.REJECTED, f"provider answered {response.status_code}"
        )
    # Only a 2xx proves the credential authenticated; a 3xx/4xx (endpoint or
    # request-contract problem) says nothing, so it stays inconclusive.
    if 200 <= response.status_code < 300:
        return ProbeResult(
            ProbeVerdict.ACCEPTED, f"provider answered {response.status_code}"
        )
    return ProbeResult(
        ProbeVerdict.UNAVAILABLE, f"provider answered {response.status_code}"
    )


async def _anthropic(headers: dict[str, str], http: httpx.AsyncClient) -> ProbeResult:
    try:
        response = await http.get(
            ANTHROPIC_MODELS_URL,
            headers={"anthropic-version": ANTHROPIC_VERSION, **headers},
            timeout=PROBE_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        return ProbeResult(ProbeVerdict.UNAVAILABLE, type(exc).__name__)
    return _verdict_for(response)


async def probe_anthropic_api_key(secret: str, http: httpx.AsyncClient) -> ProbeResult:
    return await _anthropic({"x-api-key": secret}, http)


async def probe_anthropic_oauth(secret: str, http: httpx.AsyncClient) -> ProbeResult:
    return await _anthropic(
        {"authorization": f"Bearer {secret}", "anthropic-beta": ANTHROPIC_OAUTH_BETA},
        http,
    )


def _bearer_catalog_probe(url: str) -> Probe:
    """An OpenAI-compatible provider's catalog read, on its row's endpoint (460)."""

    async def probe(secret: str, http: httpx.AsyncClient) -> ProbeResult:
        try:
            response = await http.get(
                url,
                headers={"Authorization": f"Bearer {secret}"},
                timeout=PROBE_TIMEOUT_SECONDS,
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            return ProbeResult(ProbeVerdict.UNAVAILABLE, type(exc).__name__)
        return _verdict_for(response)

    return probe


def _byok_catalog_probes(
    providers: Iterable[ModelProvider] | None = None,
) -> dict[tuple[CredentialProvider, CredentialKind], Probe]:
    """One probe per ``LITELLM_BYOK`` row from the row's own catalog endpoint."""
    probes: dict[tuple[CredentialProvider, CredentialKind], Probe] = {}
    for row in providers if providers is not None else MODEL_PROVIDERS.values():
        upstream = row.upstream
        if (
            row.delivery is not DeliveryMode.LITELLM_BYOK
            or not row.credential_kinds
            or upstream is None
            or upstream.catalog_path is None
        ):
            continue
        probes[(row.credential_provider, CredentialKind.API_KEY)] = (
            _bearer_catalog_probe(f"{upstream.api_base}{upstream.catalog_path}")
        )
    return probes


def _compute_identity_probes(
    providers: Iterable[ComputeProvider] | None = None,
) -> dict[tuple[CredentialProvider, CredentialKind], Probe]:
    """One probe per compute provider kind, on the row's own identity endpoint."""
    rows = providers if providers is not None else COMPUTE_PROVIDERS.values()
    return {
        (row.credential_provider, kind): _bearer_catalog_probe(row.identity_url)
        for row in rows
        for kind in row.credential_kinds
    }


def _graphql_viewer_verdict(response: httpx.Response) -> ProbeResult:
    """Evaluate a GraphQL viewer response: 401/403 rejects, errors are unavailable."""
    if response.status_code in (401, 403):
        return ProbeResult(
            ProbeVerdict.REJECTED, f"provider answered {response.status_code}"
        )
    if not (200 <= response.status_code < 300):
        return ProbeResult(
            ProbeVerdict.UNAVAILABLE, f"provider answered {response.status_code}"
        )
    try:
        payload = response.json()
    except ValueError:
        return ProbeResult(ProbeVerdict.UNAVAILABLE, "provider returned invalid json")
    if not isinstance(payload, dict):
        return ProbeResult(
            ProbeVerdict.UNAVAILABLE, "provider returned non-object json"
        )
    errors = payload.get("errors")
    if errors is not None and errors != []:
        return ProbeResult(ProbeVerdict.UNAVAILABLE, "provider returned graphql errors")
    data = payload.get("data")
    viewer = data.get("viewer") if isinstance(data, dict) else None
    viewer_id = viewer.get("id") if isinstance(viewer, dict) else None
    if isinstance(viewer_id, str) and viewer_id.strip():
        return ProbeResult(
            ProbeVerdict.ACCEPTED, f"provider answered {response.status_code}"
        )
    return ProbeResult(ProbeVerdict.UNAVAILABLE, "provider returned missing viewer id")


def require_header_safe_secret(secret: str) -> None:
    """Refuse secrets with non-ASCII, whitespace, or control chars before HTTP."""
    if not secret.isascii() or any(
        ch.isspace() or not ch.isprintable() for ch in secret
    ):
        raise CredentialShapeRejected(
            "Enter the API key using printable ASCII characters with no whitespace "
            "or control characters"
        )


def _graphql_viewer_probe(url: str) -> Probe:
    """A GraphQL service probe using raw Authorization header and no redirects."""

    async def probe(secret: str, http: httpx.AsyncClient) -> ProbeResult:
        """Send a minimal read-only viewer query to *url*."""
        require_header_safe_secret(secret)
        try:
            response = await http.post(
                url,
                headers={"Authorization": secret, "Content-Type": "application/json"},
                json={"query": LINEAR_VIEWER_QUERY},
                timeout=PROBE_TIMEOUT_SECONDS,
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            return ProbeResult(ProbeVerdict.UNAVAILABLE, type(exc).__name__)
        return _graphql_viewer_verdict(response)

    return probe


def _service_identity_probes(
    providers: Iterable[ServiceProvider] | None = None,
) -> dict[tuple[CredentialProvider, CredentialKind], Probe]:
    """One read-only identity probe per service provider kind."""
    rows = providers if providers is not None else SERVICE_PROVIDERS.values()
    return {
        (row.credential_provider, kind): _graphql_viewer_probe(row.identity_url)
        for row in rows
        for kind in row.credential_kinds
    }


#: The registry: add a row here, never a branch at the call site.
LIVE_PROBES: dict[tuple[CredentialProvider, CredentialKind], Probe] = {
    **_byok_catalog_probes(),
    **_compute_identity_probes(),
    **_service_identity_probes(),
    (CredentialProvider.ANTHROPIC, CredentialKind.API_KEY): probe_anthropic_api_key,
    (
        CredentialProvider.ANTHROPIC,
        CredentialKind.OAUTH_SUBSCRIPTION,
    ): probe_anthropic_oauth,
}


async def probe_credential(
    provider: CredentialProvider,
    kind: CredentialKind,
    secret: str,
    *,
    http: httpx.AsyncClient,
) -> ProbeResult | None:
    """The provider's verdict on this material, or None when no probe is registered."""
    probe = LIVE_PROBES.get((provider, kind))
    if probe is None:
        return None
    return await probe(secret, http)
