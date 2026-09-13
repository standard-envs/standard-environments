from __future__ import annotations

import time

import pytest

from ge_core.adapters.cloud_run_identity import CloudRunIdentityTokenProvider


@pytest.mark.asyncio
async def test_identity_token_is_cached_until_refresh_window(monkeypatch) -> None:
    calls = 0

    def fetch(_request, audience: str) -> str:
        nonlocal calls
        calls += 1
        assert audience == "https://management.example"
        return "secret-id-token"

    monkeypatch.setattr(
        "ge_core.adapters.cloud_run_identity.id_token.fetch_id_token", fetch
    )
    monkeypatch.setattr(
        "ge_core.adapters.cloud_run_identity.google.auth.jwt.decode",
        lambda _token, verify: {"exp": time.time() + 600},
    )
    provider = CloudRunIdentityTokenProvider("https://management.example")

    assert await provider() == "secret-id-token"
    assert await provider() == "secret-id-token"
    assert calls == 1


@pytest.mark.asyncio
async def test_identity_token_without_expiry_is_rejected(monkeypatch) -> None:
    monkeypatch.setattr(
        "ge_core.adapters.cloud_run_identity.id_token.fetch_id_token",
        lambda _request, _audience: "secret-id-token",
    )
    monkeypatch.setattr(
        "ge_core.adapters.cloud_run_identity.google.auth.jwt.decode",
        lambda _token, verify: {},
    )
    provider = CloudRunIdentityTokenProvider("https://management.example")

    with pytest.raises(RuntimeError, match="no expiry") as caught:
        await provider()

    assert "secret-id-token" not in str(caught.value)
