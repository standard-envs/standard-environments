"""Refresh subscription sign-ins against their providers' OAuth token endpoints.

Codex `auth.json` (ticket 166) and grok `auth.json` both rotate the refresh token on
every refresh, so whichever copy refreshes last owns the session. The vault copy is
refreshed here; the operator's laptop CLI must not share the login (ADR-0008)."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Any, cast

import httpx

from ge_core.credentials.grok_session import (
    GROK_ISSUER,
    GrokSessionInvalid,
    grok_session_entry,
    grok_session_expiry,
)
from ge_core.models.credential import CredentialKind, CredentialProvider

#: Codex CLI 0.153 constants, read from the installed binary on 2026-09-03. The client
#: id is not one: each sign-in names its own (`codex_client_id`), and Codex changed it.
CODEX_TOKEN_URL = "https://auth.openai.com/oauth/token"
CODEX_SCOPE = "openid profile email"
#: xAI's OIDC token endpoint, from `https://auth.x.ai/.well-known/openid-configuration`.
GROK_TOKEN_URL = f"{GROK_ISSUER}/oauth2/token"
REQUEST_TIMEOUT_SECONDS = 20.0
#: A token reply is a small JSON object. A larger or compressed body is not decoded.
_MAX_REFRESH_BODY_BYTES = 65_536
#: An OAuth token is a short secret. A longer field is not stored.
_MAX_TOKEN_CHARS = 16_384


class OAuthRefreshRefused(Exception):
    """The provider rejected the refresh token: the session is dead, re-login."""


class OAuthRefreshUnavailable(Exception):
    """The provider could not be reached or answered 5xx; try again later."""


@dataclass(frozen=True)
class RefreshedAuth:
    blob: str
    expires_at: datetime | None
    refreshed_at: datetime


def jwt_expiry(token: str) -> datetime | None:
    """The `exp` claim of an unverified JWT, or None when unreadable."""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (ValueError, TypeError, binascii.Error, RecursionError):
        return None
    exp = claims.get("exp") if isinstance(claims, dict) else None
    if isinstance(exp, bool) or not isinstance(exp, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(exp, UTC)
    except (OverflowError, OSError, ValueError):
        # An out-of-range `exp` is unreadable, not a crash for the sweep.
        return None


def codex_refresh_token(blob: str) -> str | None:
    try:
        parsed = json.loads(blob)
    except (ValueError, RecursionError):
        return None
    tokens = parsed.get("tokens") if isinstance(parsed, dict) else None
    token = tokens.get("refresh_token") if isinstance(tokens, dict) else None
    return token if isinstance(token, str) and token else None


def _jwt_claims(token: object) -> dict[str, Any]:
    """The claims of an unverified JWT, or {} when it is not one."""
    parts = token.split(".") if isinstance(token, str) else []
    if len(parts) != 3:
        return {}
    try:
        claims = json.loads(
            base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))
        )
    except (ValueError, TypeError, binascii.Error, RecursionError):
        return {}
    return claims if isinstance(claims, dict) else {}


def codex_client_id(blob: str) -> str | None:
    """The OAuth client a Codex auth.json signed in with: the access token's
    `client_id`, else the id token's `aud` (OIDC puts the client id there)."""
    try:
        tokens = json.loads(blob).get("tokens")
    except (ValueError, AttributeError, RecursionError):
        return None
    if not isinstance(tokens, dict):
        return None
    client = _jwt_claims(tokens.get("access_token")).get("client_id")
    if not client:
        aud = _jwt_claims(tokens.get("id_token")).get("aud")
        client = aud[0] if isinstance(aud, list) and len(aud) == 1 else aud
    return client if isinstance(client, str) and client else None


async def refresh_codex_auth_json(
    blob: str,
    *,
    http: httpx.AsyncClient | None = None,
    token_url: str = CODEX_TOKEN_URL,
    now: datetime | None = None,
) -> RefreshedAuth:
    """A new `auth.json` with rotated tokens, or a typed refusal."""
    refresh_token = codex_refresh_token(blob)
    if refresh_token is None:
        raise OAuthRefreshRefused("auth.json carries no refresh token")
    # OpenAI refuses a refresh token presented under another client (HTTP 401).
    client_id = codex_client_id(blob)
    if client_id is None:
        raise OAuthRefreshRefused("auth.json names no OAuth client")
    body = await _exchange(
        token_url,
        http=http,
        json_body={
            "client_id": client_id,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "scope": CODEX_SCOPE,
        },
    )
    access = body["access_token"]
    parsed = json.loads(blob)
    tokens = dict(parsed.get("tokens") or {})
    tokens["access_token"] = access
    for field in ("refresh_token", "id_token"):
        value = body.get(field)
        if value is None or value == "":
            continue
        stored = _stored_token(value)
        if stored is None:
            raise OAuthRefreshUnavailable("token endpoint returned an unusable token")
        tokens[field] = stored
    moment = now or datetime.now(UTC)
    parsed["tokens"] = tokens
    parsed["last_refresh"] = moment.isoformat().replace("+00:00", "Z")
    return RefreshedAuth(
        blob=json.dumps(parsed, indent=2) + "\n",
        expires_at=jwt_expiry(access),
        refreshed_at=moment,
    )


def _codex_account(blob: str) -> tuple[str, str] | None:
    """Whose sign-in *blob* is by its access token's claims: the ChatGPT account and the
    person in it. None unless both are named."""
    try:
        tokens = json.loads(blob).get("tokens")
    except (ValueError, AttributeError, RecursionError):
        return None
    access = tokens.get("access_token") if isinstance(tokens, dict) else None
    claims = _jwt_claims(access)
    auth, person = claims.get("https://api.openai.com/auth"), claims.get("sub")
    account = auth.get("chatgpt_account_id") if isinstance(auth, dict) else None
    if not (isinstance(account, str) and isinstance(person, str)):
        return None
    return (account, person) if account and person else None


async def take_back_codex_auth_json(
    saved: str,
    returned: str,
    *,
    http: httpx.AsyncClient | None = None,
    now: datetime | None = None,
) -> RefreshedAuth | None:
    """*saved*, renewed by OpenAI with the refresh token in *returned*, a file someone
    else wrote and nothing else of which is read; None when it has the saved token."""
    token = _stored_token(codex_refresh_token(returned))
    if token is None:
        raise OAuthRefreshRefused("the returned auth.json has no usable refresh token")
    if token == codex_refresh_token(saved):
        return None
    account = _codex_account(saved)
    if account is None:
        raise OAuthRefreshRefused("the saved auth.json names no account")
    parsed = json.loads(saved)
    parsed["tokens"]["refresh_token"] = token
    renewed = await refresh_codex_auth_json(json.dumps(parsed), http=http, now=now)
    if codex_refresh_token(renewed.blob) == token:
        raise OAuthRefreshRefused("OpenAI returned no replacement refresh token")
    if _codex_account(renewed.blob) != account:
        raise OAuthRefreshRefused("OpenAI renewed a sign-in of another account")
    return renewed


def _stored_token(value: object) -> str | None:
    """A token field short enough to store, or None when it is not."""
    if isinstance(value, str) and value and len(value) <= _MAX_TOKEN_CHARS:
        return value
    return None


def _refresh_stream(response: httpx.Response) -> AsyncIterator[bytes]:
    """Raw refresh bytes. A loaded body is already decoded."""
    if hasattr(response, "_content"):
        return response.aiter_bytes()
    raw = getattr(response, "aiter_raw", None)
    if callable(raw):
        return cast(AsyncIterator[bytes], raw())
    return response.aiter_bytes()


async def _refresh_body(response: httpx.Response) -> bytes | None:
    """The token reply, or None when it is compressed or past the cap."""
    encoding = response.headers.get("content-encoding", "").strip().lower()
    if encoding and encoding != "identity":
        return None
    declared = response.headers.get("content-length")
    if (
        declared is not None
        and declared.isdecimal()
        and int(declared) > _MAX_REFRESH_BODY_BYTES
    ):
        return None
    body = bytearray()
    async for chunk in _refresh_stream(response):
        if len(body) + len(chunk) > _MAX_REFRESH_BODY_BYTES:
            return None
        body.extend(chunk)
    return bytes(body)


async def _exchange(
    token_url: str,
    *,
    http: httpx.AsyncClient | None,
    json_body: Mapping[str, str] | None = None,
    form_body: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """POST one refresh grant: a 4xx is a dead sign-in, while an unreachable endpoint,
    429 or 5xx is retryable; returns a body carrying an access token."""
    request: dict[str, Any] = (
        {"json": dict(json_body)} if json_body is not None else {"data": form_body}
    )
    request["headers"] = {"Accept-Encoding": "identity"}

    async def send(client: httpx.AsyncClient) -> tuple[int, bytes | None]:
        """One capped token POST. The reply is not decoded past the cap."""
        async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
            async with client.stream(
                "POST", token_url, timeout=REQUEST_TIMEOUT_SECONDS, **request
            ) as response:
                return response.status_code, await _refresh_body(response)

    try:
        if http is not None:
            status, raw = await send(http)
        else:
            async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS) as client:
                status, raw = await send(client)
    except TimeoutError:
        raise OAuthRefreshUnavailable(
            "token endpoint unreachable: TimeoutError"
        ) from None
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        # InvalidURL is not an HTTPError; both are unreachable, not a dead token.
        raise OAuthRefreshUnavailable(
            f"token endpoint unreachable: {type(exc).__name__}"
        ) from None
    if status == 429:
        # A rate limit is temporary, not a spent token: retry, never re-login.
        raise OAuthRefreshUnavailable("token endpoint rate limited the refresh")
    if 400 <= status < 500:
        raise OAuthRefreshRefused(
            f"token endpoint refused the refresh token (HTTP {status})"
        )
    if status >= 500:
        raise OAuthRefreshUnavailable(f"token endpoint answered HTTP {status}")
    if raw is None:
        raise OAuthRefreshUnavailable("token endpoint returned an unusable body")
    try:
        body: Any = json.loads(raw)
    except ValueError:
        raise OAuthRefreshUnavailable("token endpoint returned no JSON") from None
    access = body.get("access_token") if isinstance(body, dict) else None
    if _stored_token(access) is None:
        raise OAuthRefreshUnavailable("token endpoint returned no access token")
    return body


def codex_auth_expiry(blob: str) -> datetime | None:
    """The access token's expiry inside a Codex auth.json, or None."""
    try:
        tokens = json.loads(blob).get("tokens")
    except (ValueError, AttributeError, RecursionError):
        return None
    access = tokens.get("access_token") if isinstance(tokens, dict) else None
    return jwt_expiry(access) if isinstance(access, str) else None


async def refresh_grok_session(
    blob: str,
    *,
    http: httpx.AsyncClient | None = None,
    now: datetime | None = None,
) -> RefreshedAuth:
    """A grok session with rotated tokens, written back in the CLI's own shape: the
    new access token as `key`, the new refresh token, and `expires_at`."""
    try:
        parsed, scope, entry = grok_session_entry(blob)
    except GrokSessionInvalid as exc:
        raise OAuthRefreshRefused(str(exc)) from None
    refresh_token = entry.get("refresh_token")
    if not isinstance(refresh_token, str) or not refresh_token:
        raise OAuthRefreshRefused("grok session carries no refresh token")
    body = await _exchange(
        GROK_TOKEN_URL,
        http=http,
        form_body={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": entry["oidc_client_id"],
        },
    )
    moment = now or datetime.now(UTC)
    lifetime = body.get("expires_in")
    try:
        expires_at = (
            moment + timedelta(seconds=lifetime)
            if isinstance(lifetime, int) and not isinstance(lifetime, bool)
            else jwt_expiry(body["access_token"])
        )
    except OverflowError:  # a lifetime no clock can hold: the token's own `exp` decides
        expires_at = jwt_expiry(body["access_token"])
    raw_refresh = body.get("refresh_token")
    if not isinstance(raw_refresh, str) or not raw_refresh:
        # The exchange spent the old single-use token; keeping it only fails later.
        raise OAuthRefreshRefused("xAI returned no replacement refresh token")
    rotated = _stored_token(raw_refresh)
    if rotated is None:
        raise OAuthRefreshUnavailable("token endpoint returned an unusable token")
    entry = dict(entry, key=body["access_token"], refresh_token=rotated)
    if expires_at is not None:
        entry["expires_at"] = expires_at.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    parsed[scope] = entry
    return RefreshedAuth(
        blob=json.dumps(parsed, indent=2) + "\n",
        expires_at=expires_at,
        refreshed_at=moment,
    )


@dataclass(frozen=True)
class SubscriptionRefresh:
    """How the platform refreshes one provider's subscription sign-in (ADR-0008)."""

    refresh: Callable[..., Awaitable[RefreshedAuth]]
    #: The stored file's access-token expiry, or None when unreadable.
    expiry: Callable[[str], datetime | None]
    #: Submit refreshes a sign-in expiring this soon, so a run starts with at least
    #: this much token left; a trial never refreshes it itself.
    preflight_lead: timedelta
    #: A launch refreshes until the token outlives the declared agent time + the lead.
    #: Off for a token that cannot outlive a long run (grok's lives 6 h).
    covers_run: bool = False
    #: Renews the saved sign-in with a refresh token its CLI came by on another machine;
    #: None where a file from there is never taken back.
    take_back: Callable[[str, str], Awaitable[RefreshedAuth | None]] | None = None


#: Each refreshable provider/kind pair; the next one is a row here.
SUBSCRIPTION_REFRESH: Mapping[
    tuple[CredentialProvider, CredentialKind], SubscriptionRefresh
] = MappingProxyType(
    {
        (CredentialProvider.OPENAI, CredentialKind.OAUTH_SUBSCRIPTION): (
            SubscriptionRefresh(
                refresh=refresh_codex_auth_json,
                expiry=codex_auth_expiry,
                preflight_lead=timedelta(hours=1),
                covers_run=True,
                take_back=take_back_codex_auth_json,
            )
        ),
        # Grok's access token lives six hours and its trial copy has no refresh
        # token, so a launch keeps at least five (the agent-phase ceiling).
        (CredentialProvider.XAI, CredentialKind.OAUTH_SUBSCRIPTION): (
            SubscriptionRefresh(
                refresh=refresh_grok_session,
                expiry=grok_session_expiry,
                preflight_lead=timedelta(hours=5),
            )
        ),
    }
)
