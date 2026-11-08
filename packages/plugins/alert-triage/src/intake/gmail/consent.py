"""The Desktop OAuth client's two fields and the refresh-token exchange the intake needs; the
one-time sign-in that stores the token stays with deep-alert-triage's setup."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

TOKEN_URI = "https://oauth2.googleapis.com/token"


class ConsentError(RuntimeError):
    """The sign-in ended without a usable refresh token."""


@dataclass(frozen=True)
class OAuthClient:
    """The two fields of a Desktop client's JSON the sign-in trusts; its addresses are not."""

    client_id: str
    client_secret: str

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> OAuthClient:
        """Read the `installed` block Google's Download JSON writes."""
        installed = config["installed"]
        return cls(client_id=installed["client_id"], client_secret=installed["client_secret"])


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
