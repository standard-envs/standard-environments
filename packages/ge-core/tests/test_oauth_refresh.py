"""Codex auth.json refresh against the OAuth token endpoint (ticket 166)."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime

import httpx
import pytest

from ge_core.credentials.oauth_refresh import (
    _MAX_REFRESH_BODY_BYTES,
    _MAX_TOKEN_CHARS,
    CODEX_TOKEN_URL,
    OAuthRefreshRefused,
    OAuthRefreshUnavailable,
    _refresh_body,
    codex_refresh_token,
    jwt_expiry,
    refresh_codex_auth_json,
)

#: The OAuth client a Codex sign-in names in its access token (Codex 0.164, 2026-10-23).
SIGN_IN_CLIENT = "app_EMoamEEZ73f0CkXaXp7hrann"


def _token(claims: dict) -> str:
    """An unsigned JWT carrying exactly `claims`."""

    def part(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{part({'alg': 'none'})}.{part(claims)}.sig"


def _jwt(exp: int, client_id: str | None = SIGN_IN_CLIENT) -> str:
    """An unsigned JWT with an `exp` claim and, as Codex's do, a `client_id` claim."""
    return _token(
        {"exp": exp} if client_id is None else {"exp": exp, "client_id": client_id}
    )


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
            "client_id": SIGN_IN_CLIENT,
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


async def test_a_sign_in_naming_no_client_is_refused_unsent() -> None:
    """A sign-in whose access token carries no `client_id` claim is refused locally."""
    posted: list[httpx.Request] = []
    blob = json.dumps(
        {"tokens": {"access_token": _jwt(1_700_000_000, None), "refresh_token": "rt"}}
    )
    transport = httpx.MockTransport(lambda r: posted.append(r) or httpx.Response(500))
    async with httpx.AsyncClient(transport=transport) as http:
        with pytest.raises(OAuthRefreshRefused, match="names no OAuth client"):
            await refresh_codex_auth_json(blob, http=http)
    assert posted == []


async def test_a_token_longer_than_the_cap_is_not_stored() -> None:
    """A huge access token is refused before it is written into the blob."""
    huge = "a" * (_MAX_TOKEN_CHARS + 1)

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": huge, "refresh_token": "rt"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(OAuthRefreshUnavailable, match="no access token") as raised:
            await refresh_codex_auth_json(AUTH, http=http)
    assert huge not in str(raised.value)


async def test_a_long_refresh_token_is_not_copied_into_the_blob() -> None:
    """A replacement refresh token past the cap is not stored."""
    huge = "r" * (_MAX_TOKEN_CHARS + 1)

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"access_token": _jwt(1_800_000_000), "refresh_token": huge},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(OAuthRefreshUnavailable, match="unusable token") as raised:
            await refresh_codex_auth_json(AUTH, http=http)
    assert huge not in str(raised.value)


async def test_a_compressed_token_reply_is_not_decoded() -> None:
    """A gzip token reply is refused before its body is inflated."""

    class _Response:
        """A compressed token reply the refresh must not read."""

        headers = {"content-encoding": "gzip", "content-length": "8"}
        status_code = 200

        async def aiter_bytes(self) -> object:
            """Decoded iteration would expand the gzip chunk first."""
            raise AssertionError("compressed body was decoded")
            yield b""

        async def aiter_raw(self) -> object:
            """The raw gzip bytes must not be inflated either."""
            raise AssertionError("compressed body was read")
            yield b""

    assert await _refresh_body(_Response()) is None  # type: ignore[arg-type]


async def test_a_declared_token_length_past_the_cap_is_not_read() -> None:
    """Content-Length over the cap ends the refresh before the body is consumed."""

    class _Response:
        """A token reply whose length header already exceeds the cap."""

        headers = {"content-length": str(_MAX_REFRESH_BODY_BYTES + 1)}
        status_code = 200

        async def aiter_bytes(self) -> object:
            """The body must not be consumed."""
            raise AssertionError("the body was read")
            yield b""

    assert await _refresh_body(_Response()) is None  # type: ignore[arg-type]


async def test_an_opaque_access_token_refreshes_under_its_id_tokens_audience() -> None:
    """With no `client_id` claim to read, the id token's `aud` names the client."""
    posted: list[dict] = []
    id_token = _token({"aud": [SIGN_IN_CLIENT]})
    blob = json.dumps(
        {
            "tokens": {
                "access_token": "opaque",
                "id_token": id_token,
                "refresh_token": "rt",
            }
        }
    )

    def respond(request: httpx.Request) -> httpx.Response:
        posted.append(json.loads(request.content))
        return httpx.Response(200, json={"access_token": _jwt(1_800_000_000)})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        await refresh_codex_auth_json(blob, http=http)
    assert [p["client_id"] for p in posted] == [SIGN_IN_CLIENT]
