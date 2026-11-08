"""GitHub access through the App: a short-lived token per use, scoped to one repository."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping

import httpx
import jwt

from ..graph.alert_triage.redact import remember

DEFAULT_BASE_URL = "https://api.github.com"
READ = {"contents": "read", "pull_requests": "read"}
WRITE = {"contents": "write", "pull_requests": "write"}
# GitHub refuses an App assertion that lasts over ten minutes or is dated ahead of its clock.
ASSERTION_SECONDS = 540
CLOCK_ALLOWANCE = 30


class GithubAppError(RuntimeError):
    """GitHub refused to issue an installation token."""


class GithubApp:
    """One App installation, from the JSON stored in Secret Manager."""

    def __init__(
        self,
        credentials: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        """Read `app_id`, `installation_id` and `private_key` from `credentials`."""
        fields = json.loads(credentials)
        self._app_id = str(fields["app_id"])
        self._installation_id = fields["installation_id"]
        self._private_key = fields["private_key"]
        self._http = httpx.Client(base_url=base_url, transport=transport, timeout=30.0)

    def _assertion(self) -> str:
        """Sign the short claim GitHub takes as proof of being the App."""
        now = int(time.time())
        claims = {"iat": now - CLOCK_ALLOWANCE, "exp": now + ASSERTION_SECONDS, "iss": self._app_id}
        return jwt.encode(claims, self._private_key, algorithm="RS256")

    def token(self, repo: str, permissions: Mapping[str, str]) -> str:
        """Mint a token for `repo` (owner/name) with only `permissions`, and remember it."""
        response = self._http.post(
            f"/app/installations/{self._installation_id}/access_tokens",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self._assertion()}",
            },
            json={"repositories": [repo.split("/")[1]], "permissions": dict(permissions)},
        )
        if response.status_code != httpx.codes.CREATED:
            raise GithubAppError(f"minting a token for {repo} returned {response.status_code}")
        token = str(response.json()["token"])
        remember(token)
        return token
