"""ADC-authorized JSON REST helper for the Google Cloud adapters a build adds; no
adapter in this repository uses it."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import Any, Protocol

import requests
from google.auth.exceptions import GoogleAuthError


class AuthorizedHttpSession(Protocol):
    """The part of `google.auth.transport.requests.AuthorizedSession` adapters use."""

    def request(self, method: str, url: str, *args: Any, **kwargs: Any) -> Any:
        """Send one authorized HTTP request."""
        ...


class AuthorizedJsonClient:
    """Thread-offloaded authorized JSON requests with uniform error conversion."""

    def __init__(
        self,
        *,
        scopes: Sequence[str],
        error_type: type[RuntimeError],
        service_label: str,
        timeout: tuple[int, int],
        session: AuthorizedHttpSession | None = None,
    ) -> None:
        """Build a client using ambient ADC for *scopes* or an injected *session*."""
        self._scopes = list(scopes)
        self._error_type = error_type
        self._service_label = service_label
        self._timeout = timeout
        self._session = session

    def _authorized(self) -> AuthorizedHttpSession:
        """The session, created from ambient ADC credentials on first use."""
        if self._session is None:
            import google.auth
            from google.auth.transport.requests import AuthorizedSession

            credentials, _ = google.auth.default(scopes=self._scopes)
            session: AuthorizedHttpSession = AuthorizedSession(credentials)
            self._session = session
            return session
        return self._session

    async def request_json(
        self,
        method: str,
        url: str,
        *,
        body: Any = None,
        params: Any = None,
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        """Send one request off the event loop and return its decoded JSON body."""
        kwargs: dict[str, Any] = {"timeout": self._timeout}
        if body is not None:
            kwargs["json"] = body
        if params is not None:
            kwargs["params"] = params
        if headers is not None:
            kwargs["headers"] = headers
        try:
            # Credential discovery may call the metadata server, so keep it off-loop.
            session = await asyncio.to_thread(self._authorized)
            response = await asyncio.to_thread(session.request, method, url, **kwargs)
        except (requests.RequestException, GoogleAuthError) as exc:
            raise self._error_type(
                f"{self._service_label} request failed: {type(exc).__name__}: {exc}"
            ) from exc
        try:
            payload = response.json() if response.content else {}
        except ValueError as exc:
            raise self._error_type(
                f"{self._service_label} {response.status_code}: body is not JSON"
            ) from exc
        if response.status_code != 200:
            error = payload.get("error") if isinstance(payload, Mapping) else None
            message = error.get("message") if isinstance(error, Mapping) else None
            raise self._error_type(
                f"{self._service_label} {response.status_code}: "
                f"{message or 'no message'}"
            )
        return payload


__all__ = ["AuthorizedHttpSession", "AuthorizedJsonClient"]
