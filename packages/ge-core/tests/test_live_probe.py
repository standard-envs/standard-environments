from __future__ import annotations

import dataclasses

import httpx
import pytest

from ge_cli_core.models.model_providers import MODEL_PROVIDERS, DeliveryMode
from ge_core.credentials.live_probe import (
    ANTHROPIC_OAUTH_BETA,
    LIVE_PROBES,
    ProbeVerdict,
    _byok_catalog_probes,
    probe_credential,
)
from ge_core.models.credential import CredentialKind, CredentialProvider


def _client(status: int, seen: list[httpx.Request]) -> httpx.AsyncClient:
    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json={})

    return httpx.AsyncClient(transport=httpx.MockTransport(respond))


@pytest.mark.parametrize(
    ("status", "verdict"),
    [
        (200, ProbeVerdict.ACCEPTED),
        (204, ProbeVerdict.ACCEPTED),
        (401, ProbeVerdict.REJECTED),
        (403, ProbeVerdict.REJECTED),
        # A non-auth 3xx/4xx does not prove the credential authenticated, so it
        # is inconclusive rather than accepted (166).
        (302, ProbeVerdict.UNAVAILABLE),
        (400, ProbeVerdict.UNAVAILABLE),
        (404, ProbeVerdict.UNAVAILABLE),
        (429, ProbeVerdict.UNAVAILABLE),
        (503, ProbeVerdict.UNAVAILABLE),
    ],
)
async def test_anthropic_status_codes_map_to_verdicts(status, verdict) -> None:
    seen: list[httpx.Request] = []
    async with _client(status, seen) as http:
        result = await probe_credential(
            CredentialProvider.ANTHROPIC,
            CredentialKind.OAUTH_SUBSCRIPTION,
            "sk-ant-oat01-example",
            http=http,
        )
    assert result is not None and result.verdict is verdict
    request = seen[0]
    assert request.headers["authorization"] == "Bearer sk-ant-oat01-example"
    assert request.headers["anthropic-beta"] == ANTHROPIC_OAUTH_BETA
    assert "x-api-key" not in request.headers


async def test_anthropic_api_keys_go_in_the_api_key_header() -> None:
    seen: list[httpx.Request] = []
    async with _client(200, seen) as http:
        await probe_credential(
            CredentialProvider.ANTHROPIC,
            CredentialKind.API_KEY,
            "sk-ant-api03-example",
            http=http,
        )
    assert seen[0].headers["x-api-key"] == "sk-ant-api03-example"
    assert "authorization" not in seen[0].headers


async def test_network_trouble_is_unavailable_not_rejected() -> None:
    def explode(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    async with httpx.AsyncClient(transport=httpx.MockTransport(explode)) as http:
        result = await probe_credential(
            CredentialProvider.ANTHROPIC, CredentialKind.API_KEY, "k", http=http
        )
    assert result is not None and result.verdict is ProbeVerdict.UNAVAILABLE


async def test_unregistered_pairs_have_no_probe() -> None:
    async with httpx.AsyncClient() as http:
        assert (
            await probe_credential(
                CredentialProvider.OPENROUTER, CredentialKind.API_KEY, "k", http=http
            )
            is None
        )


async def test_cheaperinference_probe_uses_bearer_header_without_echo() -> None:
    seen: list[httpx.Request] = []
    async with _client(200, seen) as http:
        result = await probe_credential(
            CredentialProvider.CHEAPERINFERENCE,
            CredentialKind.API_KEY,
            "ci-private-key",
            http=http,
        )
    assert result is not None and result.verdict is ProbeVerdict.ACCEPTED
    assert seen[0].url == "https://api.cheaperinference.com/v1/models"
    assert seen[0].headers["authorization"] == "Bearer ci-private-key"
    assert "ci-private-key" not in repr(result)


@pytest.mark.parametrize(
    ("status", "verdict"),
    [
        (200, ProbeVerdict.ACCEPTED),
        (401, ProbeVerdict.REJECTED),
        (403, ProbeVerdict.REJECTED),
        (429, ProbeVerdict.UNAVAILABLE),
        (503, ProbeVerdict.UNAVAILABLE),
    ],
)
async def test_cheaperinference_probe_distinguishes_auth_rejection_from_outage(
    status: int, verdict: ProbeVerdict
) -> None:
    seen: list[httpx.Request] = []
    async with _client(status, seen) as http:
        result = await probe_credential(
            CredentialProvider.CHEAPERINFERENCE,
            CredentialKind.API_KEY,
            "ci-private-key",
            http=http,
        )

    assert result is not None and result.verdict is verdict


async def test_deepseek_probe_reads_the_rows_catalog_endpoint() -> None:
    """460 review: a revoked DeepSeek key must fail preflight, not the VM."""
    seen: list[httpx.Request] = []
    async with _client(401, seen) as http:
        result = await probe_credential(
            CredentialProvider.DEEPSEEK, CredentialKind.API_KEY, "ds-key", http=http
        )
    assert result is not None and result.verdict is ProbeVerdict.REJECTED
    assert seen[0].url == "https://api.deepseek.com/models"
    assert seen[0].headers["authorization"] == "Bearer ds-key"


def test_every_litellm_byok_row_has_a_live_probe() -> None:
    for row in MODEL_PROVIDERS.values():
        if row.delivery is DeliveryMode.LITELLM_BYOK and row.credential_kinds:
            assert (row.credential_provider, CredentialKind.API_KEY) in LIVE_PROBES


async def test_bearer_probe_never_follows_a_redirect_to_an_accepting_page() -> None:
    """PR 476 round 4 (CodeRabbit): a 3xx is inconclusive even when the injected
    client would follow it to a 200."""

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/models":
            return httpx.Response(302, headers={"location": "/landing"})
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), follow_redirects=True
    ) as http:
        result = await probe_credential(
            CredentialProvider.DEEPSEEK, CredentialKind.API_KEY, "ds-key", http=http
        )
    assert result is not None and result.verdict is ProbeVerdict.UNAVAILABLE


async def test_the_next_byok_row_gets_a_probe_from_its_own_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR 476 round 5 (Codex): the provider's upstream row carries the endpoint."""
    from ge_cli_core.models import provider_upstreams

    upstream = provider_upstreams.ProviderUpstream(
        CredentialProvider.DEEPSEEK,
        litellm_provider="deepseek",
        api_base="https://api.nextvendor.example/v1",
        catalog_path="/models",
    )
    monkeypatch.setattr(
        provider_upstreams,
        "PROVIDER_UPSTREAMS",
        {CredentialProvider.DEEPSEEK: upstream},
    )
    row = dataclasses.replace(MODEL_PROVIDERS["deepseek"], id="nextvendor")
    probes = _byok_catalog_probes([row])
    seen: list[httpx.Request] = []
    async with _client(200, seen) as http:
        result = await probes[(row.credential_provider, CredentialKind.API_KEY)](
            "nv-key", http
        )
    assert result.verdict is ProbeVerdict.ACCEPTED
    assert seen[0].url == "https://api.nextvendor.example/v1/models"
    monkeypatch.setattr(
        provider_upstreams,
        "PROVIDER_UPSTREAMS",
        {CredentialProvider.DEEPSEEK: dataclasses.replace(upstream, catalog_path=None)},
    )
    assert not _byok_catalog_probes([row])
