"""Resolve a registry tag to its digest at launch time.

The runner image is named by tag in settings and pinned nowhere (principal
ruling, 2026-09-03): every launch asks the registry what the tag points at and
runs that digest, so the VM spec stays reproducible without an operator editing
`.env` after each build on the beast host.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

import httpx

from .credentials import service_account_credentials

MANIFEST_ACCEPT = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)
DEFAULT_TTL_SECONDS = 300.0


class ImageResolveError(RuntimeError):
    """The registry did not answer with a digest for the tag."""


class ImageResolver(Protocol):
    async def digest_for(self, reference: str) -> str: ...


def split_reference(reference: str) -> tuple[str, str, str]:
    """`host/path:tag` -> (host, path, tag). A digest reference raises."""
    if "@sha256:" in reference:
        raise ValueError("reference already names a digest")
    host, sep, rest = reference.partition("/")
    if not sep or "." not in host and ":" not in host and host != "localhost":
        raise ValueError(f"reference {reference!r} has no registry host")
    path, sep, tag = rest.rpartition(":")
    if not sep or "/" in tag or not path or not tag:
        raise ValueError(f"reference {reference!r} has no tag")
    return host, path, tag


class RegistryImageResolver:
    """HEAD the manifest with the worker's own credential; cache per tag."""

    def __init__(
        self,
        *,
        credentials_info: dict[str, Any] | None = None,
        token: Callable[[], Awaitable[str]] | None = None,
        http: httpx.AsyncClient | None = None,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if token is None and credentials_info is None:
            raise ValueError("a token provider or service-account info is required")
        self._token = token or self._service_account_token(credentials_info or {})
        self._http = http
        self._ttl = ttl_seconds
        self._clock = clock
        self._cache: dict[str, tuple[float, str]] = {}
        self._lock = asyncio.Lock()

    @staticmethod
    def _service_account_token(
        info: dict[str, Any],
    ) -> Callable[[], Awaitable[str]]:
        credentials = service_account_credentials(info)

        def refresh() -> str:
            from google.auth.transport.requests import Request

            if not credentials.valid:
                credentials.refresh(Request())
            return str(credentials.token)

        async def token() -> str:
            return await asyncio.to_thread(refresh)

        return token

    async def digest_for(self, reference: str) -> str:
        if "@sha256:" in reference:
            return reference
        host, path, tag = split_reference(reference)
        async with self._lock:
            cached = self._cache.get(reference)
            if cached is not None and cached[0] > self._clock():
                return cached[1]
        # The HEAD runs outside the lock: one slow registry answer must not
        # hold every other launch, cache hits included.
        digest = await self._head(host, path, tag)
        resolved = f"{host}/{path}@{digest}"
        async with self._lock:
            self._cache[reference] = (self._clock() + self._ttl, resolved)
        return resolved

    async def _head(self, host: str, path: str, tag: str) -> str:
        url = f"https://{host}/v2/{path}/manifests/{tag}"
        headers = {
            "Accept": MANIFEST_ACCEPT,
            "Authorization": f"Bearer {await self._token()}",
        }
        owned = self._http is None
        http = self._http or httpx.AsyncClient(timeout=20.0)
        try:
            response = await http.head(url, headers=headers)
        except httpx.HTTPError as exc:
            raise ImageResolveError(
                f"{host}/{path}:{tag}: registry unreachable ({type(exc).__name__})"
            ) from exc
        finally:
            if owned:
                await http.aclose()
        if response.status_code != 200:
            raise ImageResolveError(
                f"{host}/{path}:{tag}: registry answered {response.status_code}"
            )
        digest = response.headers.get("Docker-Content-Digest", "")
        if not digest.startswith("sha256:"):
            raise ImageResolveError(f"{host}/{path}:{tag}: no digest in the manifest")
        return digest


__all__ = [
    "DEFAULT_TTL_SECONDS",
    "ImageResolveError",
    "ImageResolver",
    "RegistryImageResolver",
    "split_reference",
]
