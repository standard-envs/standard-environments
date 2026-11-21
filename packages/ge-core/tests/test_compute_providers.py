"""A compute credential starts machines: storable, checkable, never an agent's."""

from __future__ import annotations

import dataclasses

import httpx
import pytest

from ge_core.credentials.live_probe import (
    LIVE_PROBES,
    ProbeVerdict,
    _compute_identity_probes,
    probe_credential,
)
from ge_core.models.compute_providers import (
    COMPUTE_PROVIDERS,
    compute_credential_kinds,
)
from ge_core.models.credential import (
    ADMIN_KEY_REASON,
    RUNNABLE_HEALTH,
    CredentialKind,
    CredentialNotMaterialisable,
    CredentialProvider,
    CredentialShapeRejected,
    env_for,
    health_of,
    provider_display_name,
    reject_kind_without_a_path,
    usable_kinds_for,
)

HF_TOKEN = "hf_test_token_never_real_0123456789abcdef"


def _client(status: int, seen: list[httpx.Request]) -> httpx.AsyncClient:
    """A client that answers every request with *status* and records it."""

    def respond(request: httpx.Request) -> httpx.Response:
        """Record the request and answer it."""
        seen.append(request)
        return httpx.Response(status, json={})

    return httpx.AsyncClient(transport=httpx.MockTransport(respond))


@pytest.mark.parametrize("kind", list(CredentialKind))
def test_a_compute_credential_is_never_handed_to_an_agent(kind: CredentialKind) -> None:
    """`env_for` has no path for a compute credential of any kind; an admin key is
    refused for its own reason, since it cannot call a model at all."""
    with pytest.raises(CredentialNotMaterialisable) as refused:
        env_for(CredentialProvider.HUGGINGFACE, kind, HF_TOKEN)
    expected = (
        ADMIN_KEY_REASON
        if kind is CredentialKind.ADMIN_KEY
        else "never given to an agent or judge"
    )
    assert expected in str(refused.value)


def test_a_compute_token_is_storable_and_runnable_health() -> None:
    """The row's kinds are storable, so a live token reads as runnable."""
    assert usable_kinds_for(CredentialProvider.HUGGINGFACE) == frozenset(
        {CredentialKind.API_KEY}
    )
    reject_kind_without_a_path(CredentialProvider.HUGGINGFACE, CredentialKind.API_KEY)
    health = health_of(
        CredentialProvider.HUGGINGFACE, CredentialKind.API_KEY, expires_at=None
    )
    assert health in RUNNABLE_HEALTH
    assert provider_display_name(CredentialProvider.HUGGINGFACE) == "Hugging Face"


def test_a_kind_outside_the_compute_row_is_refused_at_registration() -> None:
    """A subscription kind has no row entry and is refused by shape."""
    with pytest.raises(CredentialShapeRejected) as refused:
        reject_kind_without_a_path(
            CredentialProvider.HUGGINGFACE, CredentialKind.OAUTH_SUBSCRIPTION
        )
    assert "api_key" in str(refused.value)


def test_a_model_provider_has_no_compute_kinds() -> None:
    """A model provider is not a compute provider."""
    assert compute_credential_kinds(CredentialProvider.ANTHROPIC) == frozenset()


def test_every_compute_row_has_a_live_probe() -> None:
    """Each row and kind has a save-time probe in the registry."""
    for row in COMPUTE_PROVIDERS.values():
        for kind in row.credential_kinds:
            assert (row.credential_provider, kind) in LIVE_PROBES


@pytest.mark.parametrize(
    ("status", "verdict"),
    [
        (200, ProbeVerdict.ACCEPTED),
        (401, ProbeVerdict.REJECTED),
        (503, ProbeVerdict.UNAVAILABLE),
    ],
)
async def test_huggingface_probe_reads_the_rows_identity_endpoint(
    status: int, verdict: ProbeVerdict
) -> None:
    """Recorded live 2026-10-07: 200 for a valid token, 401 for an invalid one."""
    seen: list[httpx.Request] = []
    async with _client(status, seen) as http:
        result = await probe_credential(
            CredentialProvider.HUGGINGFACE, CredentialKind.API_KEY, HF_TOKEN, http=http
        )
    assert result is not None and result.verdict is verdict
    assert seen[0].url == "https://huggingface.co/api/whoami-v2"
    assert seen[0].headers["authorization"] == f"Bearer {HF_TOKEN}"


async def test_the_next_compute_row_gets_a_probe_from_its_own_endpoint() -> None:
    """A second machine provider is a row: its probe comes from that row."""
    row = dataclasses.replace(
        COMPUTE_PROVIDERS["huggingface"],
        id="nextcloud",
        identity_url="https://api.nextcloud.example/v1/me",
    )
    probes = _compute_identity_probes([row])
    seen: list[httpx.Request] = []
    async with _client(200, seen) as http:
        result = await probes[(row.credential_provider, CredentialKind.API_KEY)](
            "nc-token", http
        )
    assert result.verdict is ProbeVerdict.ACCEPTED
    assert seen[0].url == "https://api.nextcloud.example/v1/me"
    assert compute_credential_kinds(row.credential_provider, [row]) == frozenset(
        {CredentialKind.API_KEY}
    )
