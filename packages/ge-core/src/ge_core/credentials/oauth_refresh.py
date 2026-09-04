"""Refresh a Codex `auth.json` against OpenAI's OAuth token endpoint (ticket 166).

Codex rotates the refresh token on every refresh, so whichever copy refreshes
last owns the session. The vault copy is refreshed here; the operator's
laptop CLI must not share the login (ADR-0008)."""

from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

#: Codex CLI 0.153 constants, read from the installed binary on 2026-09-03.
CODEX_TOKEN_URL = "https://auth.openai.com/oauth/token"
CODEX_CLIENT_ID = "app_69a1d78e929881919bba0dbda1f6436d"
CODEX_SCOPE = "openid profile email"
REQUEST_TIMEOUT_SECONDS = 20.0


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
    except (ValueError, TypeError, binascii.Error):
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
    except ValueError:
        return None
    tokens = parsed.get("tokens") if isinstance(parsed, dict) else None
    token = tokens.get("refresh_token") if isinstance(tokens, dict) else None
    return token if isinstance(token, str) and token else None


async def refresh_codex_auth_json(
    blob: str,
    *,
    http: httpx.AsyncClient | None = None,
    token_url: str = CODEX_TOKEN_URL,
    client_id: str = CODEX_CLIENT_ID,
    now: datetime | None = None,
) -> RefreshedAuth:
    """A new `auth.json` with rotated tokens, or a typed refusal."""
    refresh_token = codex_refresh_token(blob)
    if refresh_token is None:
        raise OAuthRefreshRefused("auth.json carries no refresh token")
    payload = {
        "client_id": client_id,
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "scope": CODEX_SCOPE,
    }
    try:
        if http is not None:
            response = await http.post(
                token_url, json=payload, timeout=REQUEST_TIMEOUT_SECONDS
            )
        else:
            async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS) as client:
                response = await client.post(token_url, json=payload)
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        # InvalidURL is not an HTTPError; both are unreachable, not a dead token.
        raise OAuthRefreshUnavailable(
            f"token endpoint unreachable: {type(exc).__name__}"
        ) from None
    if response.status_code == 429:
        # A rate limit is temporary, not a spent token: retry, never re-login.
        raise OAuthRefreshUnavailable("token endpoint rate limited the refresh")
    if 400 <= response.status_code < 500:
        raise OAuthRefreshRefused(
            f"token endpoint refused the refresh token (HTTP {response.status_code})"
        )
    if response.status_code >= 500:
        raise OAuthRefreshUnavailable(
            f"token endpoint answered HTTP {response.status_code}"
        )
    try:
        body: Any = response.json()
    except ValueError:
        raise OAuthRefreshUnavailable("token endpoint returned no JSON") from None
    access = body.get("access_token") if isinstance(body, dict) else None
    if not isinstance(access, str) or not access:
        raise OAuthRefreshUnavailable("token endpoint returned no access token")
    parsed = json.loads(blob)
    tokens = dict(parsed.get("tokens") or {})
    tokens["access_token"] = access
    for field in ("refresh_token", "id_token"):
        value = body.get(field)
        if isinstance(value, str) and value:
            tokens[field] = value
    moment = now or datetime.now(UTC)
    parsed["tokens"] = tokens
    parsed["last_refresh"] = moment.isoformat().replace("+00:00", "Z")
    return RefreshedAuth(
        blob=json.dumps(parsed, indent=2) + "\n",
        expires_at=jwt_expiry(access),
        refreshed_at=moment,
    )
