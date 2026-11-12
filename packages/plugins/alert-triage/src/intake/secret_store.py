"""Credentials read from Secret Manager when they are needed, so none sits in the environment."""

from __future__ import annotations

import base64
from collections.abc import Callable

import httpx

DEFAULT_BASE_URL = "https://secretmanager.googleapis.com"
GMAIL_CLIENT_SECRET = "alert-triage-gmail-oauth-client"
GMAIL_TOKEN_SECRET = "alert-triage-gmail-refresh-token"
#: The Web OAuth client the "Sign in again" link uses; a Desktop client takes loopback only.
GMAIL_WEB_CLIENT_SECRET = "alert-triage-gmail-web-client"
SLACK_TOKEN_SECRET = "alert-triage-slack-bot-token"
#: The GitHub OAuth App the card's "Sign in to GitHub" uses: `{"client_id", "client_secret"}`.
GITHUB_CLIENT_SECRET = "alert-triage-github-oauth-client"
#: The token that sign-in returns; an OAuth App's tokens never expire.
GITHUB_TOKEN_SECRET = "alert-triage-github-oauth-token"


class SecretError(RuntimeError):
    """Secret Manager refused to return a secret."""


class SecretStore:
    """One project's secrets, read fresh each time with the caller's token."""

    def __init__(
        self,
        project: str,
        *,
        token: Callable[[], str],
        base_url: str = DEFAULT_BASE_URL,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        """Bind the project; `token` supplies a Google access token for each read."""
        self._project = project
        self._token = token
        self._http = httpx.Client(base_url=base_url, transport=transport, timeout=30.0)

    def close(self) -> None:
        """Release the HTTP connection pool."""
        self._http.close()

    def __enter__(self) -> SecretStore:
        """Use the store as a context manager that closes its pool on exit."""
        return self

    def __exit__(self, *exc: object) -> None:
        """Close the pool when the with-block ends."""
        self.close()

    def read(self, name: str) -> str:
        """Return the latest version's text and remember it for masking."""
        path = f"/v1/projects/{self._project}/secrets/{name}/versions/latest:access"
        response = self._http.get(path, headers={"Authorization": f"Bearer {self._token()}"})
        if response.status_code != httpx.codes.OK:
            raise SecretError(f"reading secret {name} returned {response.status_code}")
        value = base64.b64decode(response.json()["payload"]["data"]).decode()
        return value

    def add_version(self, name: str, value: str) -> None:
        """Store `value` as the new latest version of secret `name`."""
        path = f"/v1/projects/{self._project}/secrets/{name}:addVersion"
        data = base64.b64encode(value.encode()).decode()
        response = self._http.post(
            path, json={"payload": {"data": data}}, headers={"Authorization": f"Bearer {self._token()}"}
        )
        if response.status_code != httpx.codes.OK:
            raise SecretError(f"adding a version of secret {name} returned {response.status_code}")
