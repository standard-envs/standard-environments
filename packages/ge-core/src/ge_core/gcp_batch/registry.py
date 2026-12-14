"""Resolve a registry tag to its digest at launch time.

The runner image is named by tag in settings and pinned nowhere (principal
ruling, 2026-09-03): every launch asks the registry what the tag points at and
runs that digest, so the VM spec stays reproducible without an operator editing
`.env` after each build on the beast host.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol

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


#: Artifact Registry's Docker hosts (`<region>-docker.pkg.dev`), the only ones that
#: may receive the worker's token.
ARTIFACT_REGISTRY_SUFFIX = "-docker.pkg.dev"
_ARTIFACT_REGISTRY_HOST_RE = re.compile(
    r"^(?P<region>[a-z0-9]+(?:-[a-z0-9]+)*)-docker\.pkg\.dev$"
)


class ImageResolveError(RuntimeError):
    """The registry did not answer with a digest for the tag."""


class ImageNotFound(ImageResolveError):
    """The registry answered 404: the manifest is gone, not merely unreadable."""


class ImageMissingError(ImageNotFound):
    """An authenticated registry lookup returned a missing manifest."""


@dataclass(frozen=True)
class ImageMetadata:
    """One config read of an image: its OCI labels and its `Entrypoint`."""

    labels: dict[str, str]
    entrypoint: list[str] | None


class ImageResolver(Protocol):
    async def digest_for(self, reference: str) -> str: ...

    async def metadata_for(self, reference: str) -> ImageMetadata:
        """The image's labels and entrypoint from one config read."""
        ...

    async def confirm(self, reference: str) -> None:
        """Raise ImageNotFound unless the digest reference's manifest exists now."""
        ...


def _normalize_ar_host(host: str) -> str:
    """Strip default HTTPS port (`:443`, `:0443`, ...) from a strict AR host."""
    base, colon, port = host.rpartition(":")
    if (
        colon
        and port.isascii()
        and port.isdecimal()
        and int(port) == 443
        and _ARTIFACT_REGISTRY_HOST_RE.fullmatch(base) is not None
    ):
        return base
    return host


def _artifact_registry_region(host: str) -> str | None:
    """Return `<region>` only when *host* is strictly `<region>-docker.pkg.dev`."""
    match = _ARTIFACT_REGISTRY_HOST_RE.fullmatch(host)
    return match.group("region") if match is not None else None


def registry_region_for(*references: str | None) -> str | None:
    """Extract the GCP region from the first `<region>-docker.pkg.dev[:443]` ref."""
    for reference in references:
        if not reference:
            continue
        stripped = reference.strip()
        if not stripped or any(ch.isspace() for ch in stripped):
            continue
        host = _normalize_ar_host(stripped.split("/", 1)[0])
        region = _artifact_registry_region(host)
        if region is not None:
            return region
    return None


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
    return _normalize_ar_host(host), path, tag


class RegistryImageResolver:
    """HEAD the manifest with the worker's own credential and keep no lookup result:
    the registry owns tags and configs, so every lookup reads it (Code rule 13)."""

    def __init__(
        self,
        *,
        credentials: Any | None = None,
        token: Callable[[], Awaitable[str]] | None = None,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        """Read tokens from `token`, else from the worker's `credentials`."""
        if token is None and credentials is None:
            raise ValueError("a token provider or worker credentials are required")
        self._token = token or self._credentials_token(credentials)
        self._http = http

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

    async def digest_for(self, reference: str) -> str:
        """The digest the registry names for a tag now; a digest passes through."""
        if "@sha256:" in reference:
            return reference
        host, path, tag = split_reference(reference)
        return f"{host}/{path}@{await self._head(host, path, tag)}"

    async def fresh_digest_for(self, reference: str) -> str:
        """Read the tag like `digest_for`, or prove a pinned digest still exists."""
        # Launches retain the returned digest; a re-read tag can name another digest.
        if "@sha256:" in reference:
            host, path, expected = _split_digest_reference(reference)
            digest = await self._head(host, path, expected)
            if digest != expected:
                raise ImageResolveError(f"{reference}: manifest digest mismatch")
            return reference
        return await self.digest_for(reference)

    async def _bearer(self, host: str, what: str, *, url: str | None = None) -> str:
        """The registry token, or ImageResolveError: a refresh failure is a
        registry fault (unreadable), never an exception out of submit or status."""
        if _artifact_registry_region(host) is None:
            # The token is the worker's/VM's cloud-platform credential: strictly
            # `<region>-docker.pkg.dev` hosts only (no ?, #, @, :, / or extra labels).
            raise ImageResolveError(
                f"{what}: {host} is not Artifact Registry, so no credential is sent"
            )
        if url is not None:
            try:
                parsed = httpx.URL(url)
            except httpx.InvalidURL as exc:
                raise ImageResolveError(
                    f"{what}: invalid registry URL, so no credential is sent"
                ) from exc
            if (
                parsed.scheme != "https"
                or parsed.port is not None
                or parsed.host != host
                or _artifact_registry_region(parsed.host or "") is None
            ):
                raise ImageResolveError(
                    f"{what}: parsed host {parsed.host!r} is not Artifact Registry, "
                    "so no credential is sent"
                )
        try:
            return await self._token()
        except TOKEN_FAILURES as exc:
            raise ImageResolveError(
                f"{what}: registry token unavailable ({type(exc).__name__})"
            ) from exc

    async def _head(self, host: str, path: str, tag: str) -> str:
        url = f"https://{host}/v2/{path}/manifests/{tag}"
        token = await self._bearer(host, f"{host}/{path}:{tag}", url=url)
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

    async def compressed_bytes_for(self, reference: str) -> int | None:
        """The linux/amd64 image's compressed layer and config bytes, or None when the
        registry cannot say; it sizes the boot disk (f7b5d84f: 72 GiB on 50 GB)."""
        resolved = (
            reference if "@sha256:" in reference else await self.digest_for(reference)
        )
        host, path, digest = _split_digest_reference(resolved)
        manifest = await self._platform_manifest(host, path, digest)
        if not manifest:
            return None
        sizes = [
            item.get("size")
            for item in [manifest.get("config") or {}, *(manifest.get("layers") or [])]
            if isinstance(item, dict)
        ]
        return sum(size for size in sizes if isinstance(size, int)) or None

    async def compressed_layer_bytes_by_region(
        self,
        references: Iterable[str] = (),
        *,
        cached_diff_ids: Collection[str] = (),
        platforms: Mapping[str, str] | None = None,
        targets: Sequence[tuple[str, str]] | None = None,
        transferred_blobs: Mapping[str, Collection[str]]
        | Mapping[tuple[str, str], Collection[str]]
        | None = None,
        exclude_blobs: Collection[str] = (),
        seen_blobs_out: set[str] | None = None,
    ) -> dict[str, int] | None:
        """Sum deduplicated uncached compressed AR bytes by region and platform.

        Preserves caller order when *targets* or an ordered *references*
        `list`/`tuple` is passed so shared blobs attribute to the registry that
        actually pulled them first; *targets* (`[(ref, platform), ...]`) lets one
        call deduplicate shared blobs across multiple platforms of the same index
        within one builder. When *transferred_blobs* is given (keyed by `ref` or
        `(ref, platform)`), any blob positively observed on one or more targets
        is attributed only to those supplying targets.
        """
        ordered_targets: list[tuple[str, str]]
        if targets is not None:
            seen_target_keys: set[tuple[str, tuple[str, str, str | None]]] = set()
            ordered_targets = []
            for ref, plat in targets:
                if not ref or registry_region_for(ref) is None:
                    continue
                clean_plat = plat.strip() or "linux/amd64"
                target_key = (ref, _parse_platform(clean_plat))
                if target_key in seen_target_keys:
                    continue
                seen_target_keys.add(target_key)
                ordered_targets.append((ref, clean_plat))
        else:
            if isinstance(references, (list, tuple)):
                ar_refs = list(
                    dict.fromkeys(
                        ref
                        for ref in references
                        if ref and registry_region_for(ref) is not None
                    )
                )
            else:
                ar_refs = sorted(
                    {
                        ref
                        for ref in references
                        if ref and registry_region_for(ref) is not None
                    }
                )
            ordered_targets = [
                (
                    ref,
                    platforms.get(ref, "linux/amd64")
                    if platforms is not None
                    else "linux/amd64",
                )
                for ref in ar_refs
            ]
        if not ordered_targets:
            return {}
        blob_suppliers: dict[
            str, set[str | tuple[str, tuple[str, str, str | None]]]
        ] = {}
        if transferred_blobs is not None:
            for sup_key, digests in transferred_blobs.items():
                norm_key: str | tuple[str, tuple[str, str, str | None]] = (
                    (sup_key[0], _parse_platform(sup_key[1] or "linux/amd64"))
                    if isinstance(sup_key, tuple)
                    else sup_key
                )
                for sup_digest in digests:
                    if isinstance(sup_digest, str) and sup_digest:
                        blob_suppliers.setdefault(sup_digest, set()).add(norm_key)
        cached = frozenset(cached_diff_ids)
        seen: set[str] = set(exclude_blobs)
        by_region: dict[str, int] = {}
        for reference, target_platform in ordered_targets:
            region = registry_region_for(reference)
            if region is None:
                continue
            resolved = (
                reference
                if "@sha256:" in reference
                else await self.digest_for(reference)
            )
            host, path, digest = _split_digest_reference(resolved)
            manifest = await self._platform_manifest(
                host, path, digest, platform=target_platform
            )
            if manifest is None:
                return None
            if manifest is False:
                continue
            layers = manifest.get("layers") or []
            diff_ids: list[str] | None = None
            if cached and layers:
                diff_ids = await self._config_diff_ids(host, path, manifest)
                # When a nonempty host cache baseline cannot be reconciled against
                # manifest layers, treat transfer usage as unknown rather than
                # billing already-cached layers as uncached bytes.
                if diff_ids is None or len(diff_ids) != len(layers):
                    return None
            norm_target = (
                reference,
                _parse_platform(target_platform or "linux/amd64"),
            )
            layer_bytes = 0
            uncached_layer_seen = False
            for idx, item in enumerate(layers):
                if not isinstance(item, dict):
                    continue
                if (
                    cached
                    and diff_ids is not None
                    and idx < len(diff_ids)
                    and diff_ids[idx] in cached
                ):
                    continue
                uncached_layer_seen = True
                size = item.get("size")
                if not isinstance(size, int) or size < 0:
                    continue
                blob_digest = item.get("digest")
                if isinstance(blob_digest, str) and blob_digest:
                    suppliers = blob_suppliers.get(blob_digest)
                    if (
                        suppliers is not None
                        and norm_target not in suppliers
                        and reference not in suppliers
                    ):
                        continue
                    if blob_digest in seen:
                        continue
                    seen.add(blob_digest)
                layer_bytes += size
            # Skip config when every layer of a multi-layer image is already cached.
            added = layer_bytes
            cfg = manifest.get("config")
            if (not layers or uncached_layer_seen) and isinstance(cfg, dict):
                size = cfg.get("size")
                blob_digest = cfg.get("digest")
                if isinstance(size, int) and size >= 0:
                    if not isinstance(blob_digest, str) or not blob_digest:
                        added += size
                    elif blob_digest not in seen:
                        seen.add(blob_digest)
                        added += size
            if added:
                by_region[region] = by_region.get(region, 0) + added
        if seen_blobs_out is not None:
            seen_blobs_out.update(seen)
        return by_region

    async def compressed_layer_bytes_for(
        self,
        references: Iterable[str],
        *,
        cached_diff_ids: Collection[str] = (),
    ) -> int | None:
        """Sum deduplicated uncached linux/amd64 compressed AR bytes across refs."""
        by_region = await self.compressed_layer_bytes_by_region(
            references, cached_diff_ids=cached_diff_ids
        )
        return None if by_region is None else sum(by_region.values())

    async def _config_diff_ids(
        self, host: str, path: str, manifest: Mapping[str, Any]
    ) -> list[str] | None:
        """Return OCI `rootfs.diff_ids` for *manifest*, or None when unreadable."""
        config = manifest.get("config")
        config_digest = config.get("digest") if isinstance(config, dict) else None
        if not isinstance(config_digest, str) or not config_digest:
            return None
        blob = await self._get_json(host, path, "blobs", config_digest, CONFIG_ACCEPT)
        if not isinstance(blob, dict):
            return None
        rootfs = blob.get("rootfs")
        diff_ids = rootfs.get("diff_ids") if isinstance(rootfs, dict) else None
        if not isinstance(diff_ids, list):
            return None
        return [d for d in diff_ids if isinstance(d, str)]

    async def metadata_for(self, reference: str) -> ImageMetadata:
        """233a: the image's OCI labels and the `Entrypoint` naming its runner module,
        from one registry config read per call, so both describe one build."""
        resolved = (
            reference if "@sha256:" in reference else await self.digest_for(reference)
        )
        host, path, digest = _split_digest_reference(resolved)
        config = await self._config(host, path, digest)
        if config is None:
            raise ImageResolveError(f"{resolved}: image labels unreadable")
        labels = config.get("Labels")
        entrypoint = config.get("Entrypoint")
        return ImageMetadata(
            labels=labels if isinstance(labels, dict) else {},
            entrypoint=(
                [str(part) for part in entrypoint]
                if isinstance(entrypoint, list)
                else None
            ),
        )

    async def _config(self, host: str, path: str, digest: str) -> dict[str, Any] | None:
        """OCI image `config` for one manifest digest: `{}` when it has none,
        `None` when the registry could not be read (never cached)."""
        manifest = await self._platform_manifest(host, path, digest)
        if manifest is False:
            return {}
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

    async def _platform_manifest(
        self,
        host: str,
        path: str,
        digest: str,
        *,
        platform: str = "linux/amd64",
    ) -> dict[str, Any] | Literal[False] | None:
        """The digest's manifest for *platform*: None when the registry could not be
        read, False when its index lists no matching platform image."""
        manifest = await self._get_json(
            host, path, "manifests", digest, MANIFEST_ACCEPT
        )
        entries = manifest.get("manifests") if manifest else None
        if not (isinstance(entries, list) and entries):
            return manifest
        platform_digest = _select_platform(entries, platform=platform)
        if platform_digest is None:
            return False
        return await self._get_json(
            host, path, "manifests", platform_digest, MANIFEST_ACCEPT
        )

    async def _get_json(
        self, host: str, path: str, kind: str, ref: str, accept: str
    ) -> dict[str, Any] | None:
        """Return JSON; missing manifests raise, other read faults return None."""
        url = f"https://{host}/v2/{path}/{kind}/{ref}"
        owned = self._http is None
        http = self._http or httpx.AsyncClient(timeout=20.0)
        body = bytearray()
        try:
            token = await self._bearer(host, f"{host}/{path}@{ref}", url=url)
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
    return _normalize_ar_host(host), path, digest


def _canonical_variant(arch: str, variant: str | None) -> str | None:
    """Canonicalize OCI baseline variants without treating baselines as wildcards."""
    if arch == "amd64" and variant in (None, "v1"):
        return "v1"
    if arch == "arm64" and variant in (None, "v8"):
        return "v8"
    if arch == "arm" and variant in (None, "v7"):
        return "v7"
    return variant


def _parse_platform(platform: str) -> tuple[str, str, str | None]:
    """Normalize an OCI platform string like `linux/arm64/v8` -> `(os, arch, var)`."""
    parts = [p.strip().lower() for p in platform.split("/") if p.strip()]
    os_name = parts[0] if len(parts) >= 1 else "linux"
    arch = parts[1] if len(parts) >= 2 else "amd64"
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(arch, arch)
    variant = _canonical_variant(arch, parts[2] if len(parts) >= 3 else None)
    return os_name, arch, variant


def _select_platform(
    entries: list[Any], *, platform: str = "linux/amd64"
) -> str | None:
    """The *platform* entry of an image index (defaults to `linux/amd64`)."""
    want_os, want_arch, want_variant = _parse_platform(platform)
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        item = entry.get("platform")
        if not isinstance(item, dict):
            continue
        entry_os = str(item.get("os") or "").lower()
        entry_arch = str(item.get("architecture") or "").lower()
        entry_arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(entry_arch, entry_arch)
        entry_variant = _canonical_variant(
            entry_arch, str(item.get("variant") or "").lower() or None
        )
        if (
            entry_os == want_os
            and entry_arch == want_arch
            and entry_variant == want_variant
        ):
            digest = entry.get("digest")
            return digest if isinstance(digest, str) else None
    return None


__all__ = [
    "ImageMetadata",
    "ImageNotFound",
    "ImageResolveError",
    "ImageMissingError",
    "ImageResolver",
    "RegistryImageResolver",
    "registry_region_for",
    "split_reference",
]
