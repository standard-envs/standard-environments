"""Coalesce access-token refreshes for each GCE vault HTTP transport."""

from __future__ import annotations

from collections.abc import MutableMapping
from dataclasses import dataclass
from threading import Lock, local

from google.auth import compute_engine
from google.auth.credentials import Credentials
from google.auth.transport import Request
from google.auth.transport.requests import AuthorizedSession


@dataclass(frozen=True, slots=True)
class _AccessToken:
    """Pair the bearer value with the successful refresh that published it."""

    value: str | bytes | None
    generation: int


class _VaultGceCredentials(Credentials):
    """Keep native Google Auth preparation and retries over one GCE credential."""

    def __init__(self, source: compute_engine.Credentials) -> None:
        """Keep refresh state local to the credential behind this session."""
        super().__init__()
        self._source = source
        self._access = _AccessToken(source.token, 0)
        self._refresh_lock = Lock()
        self._refresh_required = False
        self._attempt = local()

    def _needs_refresh(self) -> bool:
        """Use the SDK's expiration skew and remember provider rejection."""
        # The SDK can set token and expiry before our refresh has published them.
        return not self._source.valid or self._refresh_required

    def _blocking_refresh(self, request: Request) -> None:
        """Refresh lazily, sharing the result with callers waiting for this token."""
        if self._needs_refresh():
            with self._refresh_lock:
                if self._needs_refresh():
                    self._refresh_source(request)

    def refresh(self, request: Request) -> None:
        """Honor an SDK 401 retry or reuse the replacement for its rejected token."""
        with self._refresh_lock:
            rejected = getattr(self._attempt, "generation", None)
            if rejected in (None, self._access.generation) or self._needs_refresh():
                self._refresh_source(request)

    def _refresh_source(self, request: Request) -> None:
        """Publish a new token generation only after a successful exchange."""
        self._refresh_required = True
        self._source.refresh(request)
        self._access = _AccessToken(self._source.token, self._access.generation + 1)
        self._refresh_required = False

    def _after_refresh(
        self, request: Request, method: str, url: str, headers: MutableMapping[str, str]
    ) -> None:
        """Preserve the SDK's regional access boundary handling."""
        self._source._after_refresh(request, method, url, headers)

    def _metric_header_for_usage(self) -> str:
        """Identify this as a native metadata credential in Google metrics."""
        return self._source._metric_header_for_usage()

    def apply(
        self, headers: MutableMapping[str, str], token: str | bytes | None = None
    ) -> None:
        """Pair the token on this HTTP attempt with its later SDK refresh call."""
        access = self._access
        self._source.apply(headers, token=access.value if token is None else token)
        self._attempt.generation = access.generation


def coalesce_vault_gce_refresh(session: AuthorizedSession) -> None:
    """Wrap a vault session's GCE credentials before the session is shared."""
    if isinstance(session.credentials, compute_engine.Credentials):
        session.credentials = _VaultGceCredentials(session.credentials)
