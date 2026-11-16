"""Cloud Run service-to-service identity tokens."""

from __future__ import annotations

import asyncio
import time

import google.auth
import google.auth.jwt
from google.auth import impersonated_credentials
from google.auth.transport.requests import Request
from google.oauth2 import id_token, service_account

_CLOUD_PLATFORM = "https://www.googleapis.com/auth/cloud-platform"


class CloudRunIdentityTokenProvider:
    """Fetch and cache an audience-bound token. With `credentials_file` (an
    impersonated or service-account ADC file) ambient ADC is never consulted."""

    def __init__(self, audience: str, credentials_file: str | None = None) -> None:
        self._audience = audience
        self._credentials_file = credentials_file
        self._token: str | None = None
        self._expires_at = 0.0
        self._fetching: asyncio.Task[str] | None = None

    async def __call__(self) -> str:
        """The cached token, else that of the one fetch in flight, which outlives any
        cancelled caller, so later callers wait on it instead of starting another."""
        if self._fresh():
            assert self._token is not None
            return self._token
        if self._fetching is None:
            self._fetching = asyncio.create_task(self._refresh())
        return await asyncio.shield(self._fetching)

    async def _refresh(self) -> str:
        """Fetch and cache a token off the event loop, then clear `_fetching`."""
        try:
            token = await asyncio.to_thread(self._fetch)
            claims = google.auth.jwt.decode(token, verify=False)
            expires_at = claims.get("exp")
            if not isinstance(expires_at, (int, float)):
                raise RuntimeError("Cloud Run identity token has no expiry")
            self._token = token
            self._expires_at = float(expires_at)
            return token
        finally:
            self._fetching = None

    def _fetch(self) -> str:
        if self._credentials_file is None:
            return id_token.fetch_id_token(Request(), self._audience)
        if isinstance(self._credentials_file, str) and self._credentials_file.endswith(
            ".json"
        ):
            source, _ = google.auth.load_credentials_from_file(
                self._credentials_file, scopes=[_CLOUD_PLATFORM]
            )
        else:
            raise RuntimeError("identity credentials file must be a .json ADC file")
        if isinstance(source, service_account.Credentials):
            creds = service_account.IDTokenCredentials.from_service_account_file(
                self._credentials_file, target_audience=self._audience
            )
        else:
            creds = impersonated_credentials.IDTokenCredentials(
                source, target_audience=self._audience, include_email=True
            )
        creds.refresh(Request())
        if not creds.token:
            raise RuntimeError("identity credentials file produced no token")
        return str(creds.token)

    def _fresh(self) -> bool:
        return self._token is not None and time.time() < self._expires_at - 60


__all__ = ["CloudRunIdentityTokenProvider"]
