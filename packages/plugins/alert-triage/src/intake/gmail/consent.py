"""The OAuth client's two fields, the refresh-token exchange the intake needs, and the
consent link and code exchange behind the "Sign in again" link in Slack."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx

TOKEN_URI = "https://oauth2.googleapis.com/token"
AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
#: Read, label and watch the mailbox; the scope the first sign-in granted.
GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.modify"


class ConsentError(RuntimeError):
    """The sign-in ended without a usable refresh token."""


@dataclass(frozen=True)
class OAuthClient:
    """The two fields of a Desktop client's JSON the sign-in trusts; its addresses are not."""

    client_id: str
    client_secret: str

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> OAuthClient:
        """Read the `web` or `installed` block Google's Download JSON writes."""
        block = config.get("web") or config["installed"]
        return cls(client_id=block["client_id"], client_secret=block["client_secret"])

    @classmethod
    def from_json(cls, text: str) -> OAuthClient:
        """Read Google's Download JSON as stored in Secret Manager."""
        return cls.from_config(json.loads(text))


def access_token(http: httpx.Client, client: OAuthClient, refresh_token: str) -> str:
    """Trade the stored refresh token for a short-lived access token."""
    response = http.post(
        TOKEN_URI,
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client.client_id,
            "client_secret": client.client_secret,
        },
    )
    body = response.json()
    if response.status_code != 200:
        raise ConsentError(f"token refresh refused: {body.get('error')}")
    return str(body["access_token"])


def consent_url(client: OAuthClient, redirect_uri: str, state: str) -> str:
    """Google's consent page for the mailbox scope, asking again so a refresh token comes back."""
    query = {
        "client_id": client.client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": GMAIL_SCOPE,
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    }
    return f"{AUTH_URI}?{urlencode(query)}"


def exchange_code(http: httpx.Client, client: OAuthClient, code: str, redirect_uri: str) -> str:
    """Trade the consent page's code for a refresh token."""
    response = http.post(
        TOKEN_URI,
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client.client_id,
            "client_secret": client.client_secret,
        },
    )
    body = response.json()
    if response.status_code != 200 or not body.get("refresh_token"):
        raise ConsentError(f"sign-in refused: {body.get('error', 'no refresh token')}")
    return str(body["refresh_token"])
