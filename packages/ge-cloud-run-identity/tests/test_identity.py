from __future__ import annotations

import time

import pytest

from ge_cloud_run_identity import CloudRunIdentityTokenProvider


@pytest.mark.asyncio
async def test_identity_token_is_cached_until_refresh_window(monkeypatch) -> None:
    calls = 0

    def fetch(_request, audience: str) -> str:
        nonlocal calls
        calls += 1
        assert audience == "https://management.example"
        return "secret-id-token"

    monkeypatch.setattr("ge_cloud_run_identity.id_token.fetch_id_token", fetch)
    monkeypatch.setattr(
        "ge_cloud_run_identity.google.auth.jwt.decode",
        lambda _token, verify: {"exp": time.time() + 600},
    )
    provider = CloudRunIdentityTokenProvider("https://management.example")

    assert await provider() == "secret-id-token"
    assert await provider() == "secret-id-token"
    assert calls == 1


@pytest.mark.asyncio
async def test_identity_token_without_expiry_is_rejected(monkeypatch) -> None:
    monkeypatch.setattr(
        "ge_cloud_run_identity.id_token.fetch_id_token",
        lambda _request, _audience: "secret-id-token",
    )
    monkeypatch.setattr(
        "ge_cloud_run_identity.google.auth.jwt.decode",
        lambda _token, verify: {},
    )
    provider = CloudRunIdentityTokenProvider("https://management.example")

    with pytest.raises(RuntimeError, match="no expiry") as caught:
        await provider()

    assert "secret-id-token" not in str(caught.value)


@pytest.mark.asyncio
async def test_a_credentials_file_mints_the_token_without_ambient_adc(
    monkeypatch, tmp_path
) -> None:
    """The worker keeps user ADC for storage; the gateway token comes from the
    impersonated file named in settings, never from GOOGLE_APPLICATION_CREDENTIALS."""
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.setattr(
        "ge_cloud_run_identity.id_token.fetch_id_token",
        lambda _request, _audience: pytest.fail("ambient ADC must not be consulted"),
    )
    path = tmp_path / "impersonated.json"
    path.write_text("{}")

    class Source:
        pass

    class IdCreds:
        def __init__(self, source, target_audience, include_email):
            assert isinstance(source, Source)
            assert target_audience == "https://management.example" and include_email
            self.token = None

        def refresh(self, _request):
            self.token = "file-id-token"

    monkeypatch.setattr(
        "ge_cloud_run_identity.google.auth.load_credentials_from_file",
        lambda file, scopes: (Source(), "project") if file == str(path) else None,
    )
    monkeypatch.setattr(
        "ge_cloud_run_identity.impersonated_credentials.IDTokenCredentials", IdCreds
    )
    monkeypatch.setattr(
        "ge_cloud_run_identity.google.auth.jwt.decode",
        lambda _token, verify: {"exp": time.time() + 600},
    )
    provider = CloudRunIdentityTokenProvider(
        "https://management.example", credentials_file=str(path)
    )

    assert await provider() == "file-id-token"
