"""Resolve a registry tag to its digest at launch time.

The runner image is named by tag in settings and pinned nowhere (principal
ruling, 2026-09-03): every launch asks the registry what the tag points at and
runs that digest, so the VM spec stays reproducible without an operator editing
`.env` after each build on the beast host.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

import httpx
from google.auth.exceptions import GoogleAuthError

#: Largest OCI manifest/config we will buffer; real configs are a few KB.
MAX_METADATA_BYTES = 1_048_576

#: What a token provider raises: google-auth refresh/transport faults, HTTP and
#: socket errors from the metadata server, and a provider that gave up (RuntimeError).
TOKEN_FAILURES: tuple[type[BaseException], ...] = (
    GoogleAuthError,
    httpx.HTTPError,
    OSError,
    RuntimeError,
)

MANIFEST_ACCEPT = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)
CONFIG_ACCEPT = ", ".join(
    (
        "application/vnd.oci.image.config.v1+json",
        "application/vnd.docker.container.image.v1+json",
        "application/octet-stream",
    )
)
DEFAULT_TTL_SECONDS = 300.0


#: Artifact Registry's Docker hosts (`<region>-docker.pkg.dev`), the only ones that
#: may receive the worker's token.
ARTIFACT_REGISTRY_SUFFIX = "-docker.pkg.dev"


class ImageResolveError(RuntimeError):
    """The registry did not answer with a digest for the tag."""


class ImageNotFound(ImageResolveError):
    """The registry answered 404: the manifest is gone, not merely unreadable."""


class ImageMissingError(ImageNotFound):
    """An authenticated registry lookup returned a missing manifest."""


class ImageResolver(Protocol):
    async def digest_for(self, reference: str) -> str: ...

    async def labels_for(self, reference: str) -> dict[str, str]: ...

    async def confirm(self, reference: str) -> None:
        """Raise ImageNotFound unless the digest reference's manifest exists now."""
        ...

    async def entrypoint_for(self, reference: str) -> list[str] | None:
        """The image's OCI Entrypoint, or None when it has none."""
        ...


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
        credentials: Any | None = None,
        token: Callable[[], Awaitable[str]] | None = None,
        http: httpx.AsyncClient | None = None,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if token is None and credentials is None:
            raise ValueError("a token provider or worker credentials are required")
        self._token = token or self._credentials_token(credentials)
        self._http = http
        self._ttl = ttl_seconds
        self._clock = clock
        self._cache: dict[str, tuple[float, str]] = {}
        self._generation: dict[
            str, int
        ] = {}  # cache writes and forget() fence ordinary in-flight lookups
        # Only explicit forget() fences a fresh probe; sibling probes may all cache.
        self._invalidation_generation: dict[str, int] = {}
        #: 187/233a: OCI config labels per resolved digest reference, cached
        #: forever -- a digest is content-addressed, so labels never change.
        self._config_cache: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()

    @staticmethod
    def _credentials_token(credentials: Any) -> Callable[[], Awaitable[str]]:
        """An access-token reader over `credentials`, refreshed when they lapse."""

        def refresh() -> str:
            from google.auth.transport.requests import Request

            if not credentials.valid:
                credentials.refresh(Request())
            return str(credentials.token)

        async def token() -> str:
            return await asyncio.to_thread(refresh)

        return token

    def forget(self, reference: str) -> None:
        """Drop the cached tag resolution (233c-2: a rebuilt tag must re-resolve)."""
        self._cache.pop(reference, None)
        self._generation[reference] = self._generation.get(reference, 0) + 1
        self._invalidation_generation[reference] = (
            self._invalidation_generation.get(reference, 0) + 1
        )

    async def digest_for(self, reference: str) -> str:
        if "@sha256:" in reference:
            return reference
        host, path, tag = split_reference(reference)
        async with self._lock:
            cached = self._cache.get(reference)
            if cached is not None and cached[0] > self._clock():
                return cached[1]
            generation = self._generation.get(reference, 0)
        # The HEAD runs outside the lock: one slow registry answer must not
        # hold every other launch, cache hits included.
        digest = await self._head(host, path, tag)
        resolved = f"{host}/{path}@{digest}"
        async with self._lock:
            if self._generation.get(reference, 0) == generation:
                self._cache[reference] = (self._clock() + self._ttl, resolved)
        return resolved

    async def fresh_digest_for(self, reference: str) -> str:
        """Return this probe's immutable digest and update the shared tag cache."""
        # Launches retain the returned digest; another fresh probe may update
        # the shared tag cache before launch. Re-reading the tag is a new lookup.
        if "@sha256:" in reference:
            host, path, expected = _split_digest_reference(reference)
            digest = await self._head(host, path, expected)
            if digest != expected:
                raise ImageResolveError(f"{reference}: manifest digest mismatch")
            return reference
        host, path, tag = split_reference(reference)
        async with self._lock:
            invalidation = self._invalidation_generation.get(reference, 0)
        resolved = f"{host}/{path}@{await self._head(host, path, tag)}"
        async with self._lock:
            if self._invalidation_generation.get(reference, 0) == invalidation:
                self._generation[reference] = self._generation.get(reference, 0) + 1
                self._cache[reference] = (self._clock() + self._ttl, resolved)
        return resolved

    async def _bearer(self, host: str, what: str) -> str:
        """The registry token, or ImageResolveError: a refresh failure is a
        registry fault (unreadable), never an exception out of submit or status."""
        if not host.endswith(ARTIFACT_REGISTRY_SUFFIX):
            # The token is the worker's cloud-platform credential: Google's hosts only.
            # Hosts come from operator env (`GE_GCPBATCH__*_IMAGE`), not users; a URL-
            # crafted host needs write access to the worker's env, which already holds
            # this credential, so the suffix check is not a boundary against that.
            raise ImageResolveError(
                f"{what}: {host} is not Artifact Registry, so no credential is sent"
            )
        try:
            return await self._token()
        except TOKEN_FAILURES as exc:
            raise ImageResolveError(
                f"{what}: registry token unavailable ({type(exc).__name__})"
            ) from exc

    async def _head(self, host: str, path: str, tag: str) -> str:
        url = f"https://{host}/v2/{path}/manifests/{tag}"
        token = await self._bearer(host, f"{host}/{path}:{tag}")
        headers = {"Accept": MANIFEST_ACCEPT, "Authorization": f"Bearer {token}"}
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
        if response.status_code == 404:
            raise ImageMissingError(f"{host}/{path}:{tag}: manifest missing")
        if response.status_code != 200:
            raise ImageResolveError(
                f"{host}/{path}:{tag}: registry answered {response.status_code}"
            )
        digest = response.headers.get("Docker-Content-Digest", "")
        if not digest.startswith("sha256:"):
            raise ImageResolveError(f"{host}/{path}:{tag}: no digest in the manifest")
        return digest

    async def confirm(self, reference: str) -> None:
        """HEAD a digest reference's manifest, never cached: the cleanup policy can
        delete an untagged pin at any time (ImageNotFound), or the read can fail."""
        host, path, digest = _split_digest_reference(reference)
        await self._head(host, path, digest)

    async def labels_for(self, reference: str) -> dict[str, str]:
        """233a: every OCI config label of the resolved image, cached per
        digest -- content-addressed, so a digest's labels never change."""
        labels = (await self._image_config(reference)).get("Labels")
        return labels if isinstance(labels, dict) else {}

    async def compressed_bytes_for(self, reference: str) -> int | None:
        """The linux/amd64 image's compressed layer and config bytes, or None when the
        registry cannot say; it sizes the boot disk (f7b5d84f: 72 GiB on 50 GB)."""
        resolved = (
            reference if "@sha256:" in reference else await self.digest_for(reference)
        )
        host, path, digest = _split_digest_reference(resolved)
        manifest = await self._get_json(
            host, path, "manifests", digest, MANIFEST_ACCEPT
        )
        entries = manifest.get("manifests") if manifest else None
        if isinstance(entries, list) and entries:
            platform_digest = _select_platform(entries)
            if platform_digest is None:
                return None
            manifest = await self._get_json(
                host, path, "manifests", platform_digest, MANIFEST_ACCEPT
            )
        if not manifest:
            return None
        sizes = [
            item.get("size")
            for item in [manifest.get("config") or {}, *(manifest.get("layers") or [])]
            if isinstance(item, dict)
        ]
        return sum(size for size in sizes if isinstance(size, int)) or None

    async def entrypoint_for(self, reference: str) -> list[str] | None:
        """The image's OCI `Entrypoint`, which names the runner module it starts."""
        entrypoint = (await self._image_config(reference)).get("Entrypoint")
        if not isinstance(entrypoint, list):
            return None
        return [str(part) for part in entrypoint]

    async def _image_config(self, reference: str) -> dict[str, Any]:
        """The resolved image's OCI config, cached per digest like its labels."""
        resolved = (
            reference if "@sha256:" in reference else await self.digest_for(reference)
        )
        async with self._lock:
            if resolved in self._config_cache:
                return self._config_cache[resolved]
        host, path, digest = _split_digest_reference(resolved)
        config = await self._config(host, path, digest)
        if config is None:
            raise ImageResolveError(f"{resolved}: image labels unreadable")
        async with self._lock:
            self._config_cache[resolved] = config
        return config

    async def _config(self, host: str, path: str, digest: str) -> dict[str, Any] | None:
        """OCI image `config` for one manifest digest: `{}` when it has none,
        `None` when the registry could not be read (never cached)."""
        manifest = await self._get_json(
            host, path, "manifests", digest, MANIFEST_ACCEPT
        )
        if manifest is None:
            return None
        entries = manifest.get("manifests")
        if isinstance(entries, list) and entries:
            platform_digest = _select_platform(entries)
            if platform_digest is None:
                return {}
            manifest = await self._get_json(
                host, path, "manifests", platform_digest, MANIFEST_ACCEPT
            )
            if manifest is None:
                return None
        config = manifest.get("config") if isinstance(manifest, dict) else None
        config_digest = config.get("digest") if isinstance(config, dict) else None
        if not isinstance(config_digest, str):
            return {}
        blob = await self._get_json(host, path, "blobs", config_digest, CONFIG_ACCEPT)
        if blob is None:
            return None
        if blob.get("architecture") not in (None, "amd64") or blob.get("os") not in (
            None,
            "linux",
        ):
            return {}
        blob_config = blob.get("config") if isinstance(blob, dict) else None
        return blob_config if isinstance(blob_config, dict) else {}

    async def _get_json(
        self, host: str, path: str, kind: str, ref: str, accept: str
    ) -> dict[str, Any] | None:
        """Return JSON; missing manifests raise, other read faults return None."""
        url = f"https://{host}/v2/{path}/{kind}/{ref}"
        owned = self._http is None
        http = self._http or httpx.AsyncClient(timeout=20.0)
        body = bytearray()
        try:
            token = await self._bearer(host, f"{host}/{path}@{ref}")
            headers = {"Accept": accept, "Authorization": f"Bearer {token}"}
            # Artifact Registry serves blobs via a 302 to a same-host download path.
            async with http.stream(
                "GET", url, headers=headers, follow_redirects=True
            ) as response:
                if response.status_code == 404 and kind == "manifests":
                    raise ImageMissingError(f"{host}/{path}@{ref}: manifest missing")
                if response.status_code != 200:
                    return None
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_METADATA_BYTES:
                        return None  # a repointed tag must not exhaust the worker
        except ImageMissingError:
            raise
        except (ImageResolveError, httpx.HTTPError):
            return None
        finally:
            if owned:
                await http.aclose()
        try:
            parsed = json.loads(bytes(body))
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None


def _split_digest_reference(reference: str) -> tuple[str, str, str]:
    """`host/path[:tag]@sha256:...` -> `(host, path, digest)`; a tag beside the
    digest is decorative, so it is dropped from the repository path."""
    ref, _, digest = reference.partition("@")
    host, sep, path = ref.partition("/")
    if not sep or not digest:
        raise ValueError(f"reference {reference!r} is not host/path@digest")
    repository, colon, tag = path.rpartition(":")
    if colon and "/" not in tag:
        path = repository
    return host, path, digest


def _select_platform(entries: list[Any]) -> str | None:
    """The `linux/amd64` entry of an image index -- the only platform built
    (`scripts/build_batch_runner_image.py --platform linux/amd64`)."""
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        platform = entry.get("platform")
        if not isinstance(platform, dict):
            continue
        if platform.get("os") == "linux" and platform.get("architecture") == "amd64":
            digest = entry.get("digest")
            return digest if isinstance(digest, str) else None
    return None


__all__ = [
    "DEFAULT_TTL_SECONDS",
    "ImageNotFound",
    "ImageResolveError",
    "ImageMissingError",
    "ImageResolver",
    "RegistryImageResolver",
    "split_reference",
]
