"""Live credential probes: one cheap authenticated read per provider/kind.

Row health (`health_of`) cannot see a token the provider revoked out of band;
the probe asks the provider before a run spends a VM on the answer."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum

import httpx

from ge_core.models.credential import CredentialKind, CredentialProvider

ANTHROPIC_MODELS_URL = "https://api.anthropic.com/v1/models?limit=1"
ANTHROPIC_VERSION = "2023-06-01"
ANTHROPIC_OAUTH_BETA = "oauth-2025-04-20"
PROBE_TIMEOUT_SECONDS = 10.0
CHEAPERINFERENCE_MODELS_URL = "https://api.cheaperinference.com/v1/models"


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


async def probe_cheaperinference_api_key(
    secret: str, http: httpx.AsyncClient
) -> ProbeResult:
    try:
        response = await http.get(
            CHEAPERINFERENCE_MODELS_URL,
            headers={"Authorization": f"Bearer {secret}"},
            timeout=PROBE_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        return ProbeResult(ProbeVerdict.UNAVAILABLE, type(exc).__name__)
    return _verdict_for(response)


#: The registry: add a row here, never a branch at the call site.
LIVE_PROBES: dict[tuple[CredentialProvider, CredentialKind], Probe] = {
    (
        CredentialProvider.CHEAPERINFERENCE,
        CredentialKind.API_KEY,
    ): probe_cheaperinference_api_key,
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
