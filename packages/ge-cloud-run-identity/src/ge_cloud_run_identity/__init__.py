"""Cloud Run service-to-service identity tokens."""

from __future__ import annotations

import asyncio
import time

import google.auth.jwt
from google.auth.transport.requests import Request
from google.oauth2 import id_token


class CloudRunIdentityTokenProvider:
    """Fetch and cache an audience-bound token from application credentials."""

    def __init__(self, audience: str) -> None:
        self._audience = audience
        self._token: str | None = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    async def __call__(self) -> str:
        if self._fresh():
            assert self._token is not None
            return self._token
        async with self._lock:
            if self._fresh():
                assert self._token is not None
                return self._token
            token = await asyncio.to_thread(
                id_token.fetch_id_token, Request(), self._audience
            )
            claims = google.auth.jwt.decode(token, verify=False)
            expires_at = claims.get("exp")
            if not isinstance(expires_at, (int, float)):
                raise RuntimeError("Cloud Run identity token has no expiry")
            self._token = token
            self._expires_at = float(expires_at)
            return token

    def _fresh(self) -> bool:
        return self._token is not None and time.time() < self._expires_at - 60


__all__ = ["CloudRunIdentityTokenProvider"]
