"""Codex auth.json refresh against the OAuth token endpoint (ticket 166)."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime

import httpx
import pytest

from ge_core.credentials.oauth_refresh import (
    CODEX_CLIENT_ID,
    CODEX_TOKEN_URL,
    OAuthRefreshRefused,
    OAuthRefreshUnavailable,
    codex_refresh_token,
    jwt_expiry,
    refresh_codex_auth_json,
)


def _jwt(exp: int) -> str:
    def part(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{part({'alg': 'none'})}.{part({'exp': exp})}.sig"


AUTH = json.dumps(
    {
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": None,
        "tokens": {
            "id_token": "old-id",
            "access_token": _jwt(1_700_000_000),
            "refresh_token": "rt-old",
            "account_id": "acct-1",
        },
        "last_refresh": "2026-08-26T16:25:00Z",
    }
)


async def test_a_refresh_rotates_the_tokens_and_reads_the_new_expiry() -> None:
    posted: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == CODEX_TOKEN_URL
        posted.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "access_token": _jwt(1_800_000_000),
                "refresh_token": "rt-new",
                "id_token": "new-id",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        refreshed = await refresh_codex_auth_json(
            AUTH, http=http, now=datetime(2026, 9, 3, 18, 0, tzinfo=UTC)
        )

    assert posted == [
        {
            "client_id": CODEX_CLIENT_ID,
            "grant_type": "refresh_token",
            "refresh_token": "rt-old",
            "scope": "openid profile email",
        }
    ]
    parsed = json.loads(refreshed.blob)
    assert parsed["tokens"]["refresh_token"] == "rt-new"
    assert parsed["tokens"]["id_token"] == "new-id"
    assert parsed["tokens"]["account_id"] == "acct-1"
    assert parsed["auth_mode"] == "chatgpt"
    assert parsed["last_refresh"] == "2026-09-03T18:00:00Z"
    assert refreshed.expires_at == datetime.fromtimestamp(1_800_000_000, UTC)
    assert codex_refresh_token(refreshed.blob) == "rt-new"


async def test_a_dead_refresh_token_is_a_refusal_not_a_retry() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "invalid_grant"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(OAuthRefreshRefused, match="HTTP 401"):
            await refresh_codex_auth_json(AUTH, http=http)


async def test_a_provider_outage_is_unavailable_not_a_refusal() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(OAuthRefreshUnavailable, match="HTTP 503"):
            await refresh_codex_auth_json(AUTH, http=http)


async def test_a_rate_limit_is_unavailable_not_a_refusal() -> None:
    """A 429 is temporary: the run retries rather than telling the operator the
    refresh token is spent and they must re-login."""

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(OAuthRefreshUnavailable, match="rate limited"):
            await refresh_codex_auth_json(AUTH, http=http)


async def test_a_malformed_token_url_is_unavailable_not_an_uncaught_crash() -> None:
    """httpx raises InvalidURL (not an HTTPError) for a malformed endpoint; the
    refresh maps it to unavailable so the sweep never dies on an unexpected type."""
    with pytest.raises(OAuthRefreshUnavailable, match="unreachable"):
        await refresh_codex_auth_json(AUTH, token_url="\x00://h")


async def test_a_blob_without_a_refresh_token_is_refused_before_any_request() -> None:
    with pytest.raises(OAuthRefreshRefused, match="no refresh token"):
        await refresh_codex_auth_json(json.dumps({"tokens": {}}))


def test_jwt_expiry_reads_the_claim_and_tolerates_junk() -> None:
    assert jwt_expiry(_jwt(1_700_000_000)) == datetime.fromtimestamp(1_700_000_000, UTC)
    assert jwt_expiry("not-a-jwt") is None


def test_jwt_expiry_tolerates_an_out_of_range_exp() -> None:
    """An exp beyond datetime's range is unreadable, never a raised OverflowError
    that would abort the whole sweep."""
    assert jwt_expiry(_jwt(10**20)) is None
    assert jwt_expiry(_jwt(-(10**20))) is None
