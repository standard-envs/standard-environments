"""Resolve a registry tag to its digest at launch time.

The runner image is named by tag in settings and pinned nowhere (principal
ruling, 2026-09-03): every launch asks the registry what the tag points at and
runs that digest, so the VM spec stays reproducible without an operator editing
`.env` after each build on the beast host.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Awaitable, Callable, Collection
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
#: A whole Artifact Registry host: no port, userinfo, query, fragment or extra label.
_ARTIFACT_REGISTRY_HOST = re.compile(
    r"(?P<location>[a-z0-9]+(?:-[a-z0-9]+)*)-docker\.pkg\.dev"
)
#: A pinned manifest or blob digest, and Docker's 12-hex layer ID (`stringid`).
_FULL_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_SHORT_ID = re.compile(r"[0-9a-f]{12}")
#: One `os`, `architecture` or `variant` word; blank or spaced parts are malformed.
_PLATFORM_PART = re.compile(r"[A-Za-z0-9._-]+")
#: OCI architecture aliases and default variants, compared as Docker compares them.
_ARCH_ALIASES = {"x86_64": "amd64", "aarch64": "arm64"}
_DEFAULT_VARIANT = {"amd64": "v1", "arm64": "v8", "arm": "v7"}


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


@dataclass(frozen=True)
class PullEvidence:
    """Layers one store reported fetching for one pulled reference (Docker 12-hex IDs
    or BuildKit digests); empty only when the store confirmed the image was cached."""

    reference: str
    platform: str
    manifest_digest: str | None
    layers: frozenset[str]


@dataclass(frozen=True)
class ObservedLayerBytes:
    """Confirmed layer payload bytes per AR location and the reported AR IDs left
    unbilled; no bytes with nothing withheld is a verified zero."""

    by_region: dict[str, int]
    withheld: frozenset[str]


class ImageResolver(Protocol):
    async def digest_for(self, reference: str) -> str: ...

    async def metadata_for(self, reference: str) -> ImageMetadata:
        """The image's labels and entrypoint from one config read."""
        ...

    async def confirm(self, reference: str) -> None:
        """Raise ImageNotFound unless the digest reference's manifest exists now."""
        ...


def _artifact_registry_location(host: str) -> str | None:
    """The `<location>` of a whole `<location>-docker.pkg.dev` host, else None."""
    match = _ARTIFACT_REGISTRY_HOST.fullmatch(host)
    return match.group("location") if match else None


def registry_region_for(*references: str | None) -> str | None:
    """The location of the first reference or bare host on a strict AR host."""
    for reference in references:
        if reference:
            location = _artifact_registry_location(reference.partition("/")[0])
            if location is not None:
                return location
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
    return host, path, tag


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

    async def _bearer(self, host: str, what: str) -> str:
        """The registry token, or ImageResolveError: a refresh failure is a
        registry fault (unreadable), never an exception out of submit or status."""
        if _artifact_registry_location(host) is None:
            # The token is a cloud-platform credential: whole AR hosts only, since a
            # pulled reference can come from a task (`attacker?x=-docker.pkg.dev`).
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
        self, host: str, path: str, digest: str
    ) -> dict[str, Any] | Literal[False] | None:
        """The digest's linux/amd64 manifest: None when the registry could not be read,
        False when its index lists no linux/amd64 image."""
        manifest = await self._get_json(
            host, path, "manifests", digest, MANIFEST_ACCEPT
        )
        entries = manifest.get("manifests") if manifest else None
        if not (isinstance(entries, list) and entries):
            return manifest
        platform_digest = _select_platform(entries)
        if platform_digest is None:
            return False
        return await self._get_json(
            host, path, "manifests", platform_digest, MANIFEST_ACCEPT
        )

    async def _get_json(
        self, host: str, path: str, kind: str, ref: str, accept: str
    ) -> dict[str, Any] | None:
        """Return JSON; missing manifests raise, other read faults return None."""
        return _json_object(await self._get_body(host, path, kind, ref, accept))

    async def _get_body(
        self, host: str, path: str, kind: str, ref: str, accept: str
    ) -> bytes | None:
        """Return the body; missing manifests raise, other read faults return None."""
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
        return bytes(body)

    async def _pinned_json(
        self, host: str, path: str, kind: str, digest: str, accept: str
    ) -> dict[str, Any] | None:
        """The manifest or blob whose bytes hash to *digest*, or None on an expected
        read or decode failure; any other error, cancellation included, propagates."""
        if not _FULL_DIGEST.fullmatch(digest):
            return None
        try:
            body = await self._get_body(host, path, kind, digest, accept)
        except (ImageResolveError, httpx.InvalidURL):
            return None
        if body is None or f"sha256:{hashlib.sha256(body).hexdigest()}" != digest:
            return None
        try:
            return _json_object(body)
        except RecursionError:
            return None

    async def _pulled_manifest(
        self, pull: PullEvidence
    ) -> tuple[str, str, dict[str, int]] | None:
        """The AR location, config digest and layer sizes *pull* fetched, or None when
        no pinned digest, exact platform, well-formed manifest and config prove them."""
        location = registry_region_for(pull.reference)
        wanted = _requested_platform(pull.platform)
        base, at, named = pull.reference.partition("@")
        digest = named if at else pull.manifest_digest
        if location is None or wanted is None or digest is None:
            return None
        if pull.manifest_digest not in (None, digest):
            return None
        try:
            host, path, _ = _split_digest_reference(f"{base}@{digest}")
        except ValueError:
            return None
        manifest = await self._pinned_json(
            host, path, "manifests", digest, MANIFEST_ACCEPT
        )
        entries = manifest.get("manifests") if manifest else None
        if entries is not None:
            pick = _exact_platform_digest(entries, wanted)
            manifest = (
                await self._pinned_json(host, path, "manifests", pick, MANIFEST_ACCEPT)
                if pick
                else None
            )
        image = _image_layers(manifest) if manifest else None
        if image is None:
            return None
        if entries is None:
            # A direct manifest names no platform, so its hash-checked config must.
            config = await self._pinned_json(
                host, path, "blobs", image[0], CONFIG_ACCEPT
            )
            if config is None or _entry_platform(config) != wanted:
                return None
        return (location, *image)

    async def observed_layer_bytes(
        self, evidence: Collection[PullEvidence] | None
    ) -> ObservedLayerBytes | None:
        """Bill each layer one store reported fetching in one phase, once, at its pinned
        manifest size; None is unavailable evidence and reads no registry (STA-998)."""
        if evidence is None:
            return None
        claims = [
            (_supplier(pull.reference), i) for pull in evidence for i in pull.layers
        ]
        sizes: dict[str, set[int]] = {}
        found: dict[str, set[str]] = {}
        withheld: set[str] = set()
        read: dict[tuple[str, str, str | None], tuple[str, str, dict[str, int]] | None]
        read = {}
        for pull in evidence:
            # Review (2026-12-15) asked to withhold non-AR pulls: they carry no AR
            # transfer and our images live only on `*-docker.pkg.dev`, so zero is right.
            # Their IDs are still in `claims`, so a blob they share stays withheld.
            if not pull.layers or not _names_artifact_registry(pull.reference):
                continue
            key = (pull.reference, pull.platform, pull.manifest_digest)
            if key not in read:
                read[key] = await self._pulled_manifest(pull)
            pulled = read[key]
            if pulled is None:
                withheld.update(pull.layers)
                continue
            matched = {i: _layer_of(i, *pulled[1:]) for i in pull.layers}
            named = {i: digest for i, digest in matched.items() if digest}
            # A rejected pull's sizes still count, so its conflict withholds a blob.
            for digest in named.values():
                sizes.setdefault(digest, set()).add(pulled[2][digest])
            if len(named) != len(matched):
                withheld.update(pull.layers)
                continue
            for observed, digest in named.items():
                found.setdefault(digest, set()).add(observed)
        by_region: dict[str, int] = {}
        for digest, reported in found.items():
            suppliers = {supplier for supplier, i in claims if _same_blob(i, digest)}
            if len(suppliers) != 1 or len(sizes[digest]) != 1:
                withheld.update(reported)
                continue
            (_, location) = suppliers.pop()
            by_region[location] = by_region.get(location, 0) + sizes[digest].pop()
        return ObservedLayerBytes(by_region=by_region, withheld=frozenset(withheld))


def _json_object(body: bytes | None) -> dict[str, Any] | None:
    """*body* parsed as a JSON object, or None."""
    try:
        parsed = json.loads(body) if body is not None else None
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _supplier(reference: str) -> tuple[str, str]:
    """Who served a pull: `("ar", location)`, or `("host", host)` for anything else."""
    location = registry_region_for(reference)
    return ("ar", location) if location else ("host", reference.partition("/")[0])


def _names_artifact_registry(reference: str) -> bool:
    """Whether *reference*'s host, lowercased and without a port, is an AR host."""
    host = reference.partition("/")[0].lower().partition(":")[0]
    return host.endswith(ARTIFACT_REGISTRY_SUFFIX)


def _same_blob(observed: str, digest: str) -> bool:
    """Whether a reported full digest or 12-hex Docker ID names *digest*."""
    if _FULL_DIGEST.fullmatch(observed):
        return observed == digest
    hex_part = digest.partition(":")[2]
    return bool(_SHORT_ID.fullmatch(observed)) and hex_part[:12] == observed


def _descriptor(item: object) -> tuple[str, int] | None:
    """A descriptor's full sha256 digest and exact size, or None if either is bad."""
    if not isinstance(item, dict) or _exact_size(item.get("size")) is None:
        return None
    digest = item.get("digest")
    return (
        (digest, item["size"])
        if isinstance(digest, str) and _FULL_DIGEST.fullmatch(digest)
        else None
    )


def _image_layers(manifest: dict[str, Any]) -> tuple[str, dict[str, int]] | None:
    """The config digest and each layer digest's size, or None when any descriptor is
    malformed or one layer digest is listed with two sizes."""
    config, layers = _descriptor(manifest.get("config")), manifest.get("layers")
    if config is None or not isinstance(layers, list):
        return None
    sizes: dict[str, int] = {}
    for item in layers:
        layer = _descriptor(item)
        if layer is None or sizes.setdefault(*layer) != layer[1]:
            return None
    return config[0], sizes


def _layer_of(observed: str, config: str, layers: dict[str, int]) -> str | None:
    """The one layer digest a reported ID names, or None when it matches the config,
    no layer or two layers (an ID of no valid form matches nothing)."""
    digests = [digest for digest in layers if _same_blob(observed, digest)]
    return (
        digests[0] if len(digests) == 1 and not _same_blob(observed, config) else None
    )


def _exact_size(value: object) -> int | None:
    """A descriptor `size` that is a nonnegative int (never a bool or float)."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _platform_key(
    os_name: object, arch: object, variant: object = None
) -> tuple[str, str, str] | None:
    """Docker's comparable `(os, arch, variant)`, or None when a given part is blank
    or malformed, whether a pull requested it or an index entry lists it."""
    os_part, arch_part = _platform_part(os_name), _platform_part(arch)
    variant_part = None if variant is None else _platform_part(variant)
    if (
        os_part is None
        or arch_part is None
        or (variant is not None and not variant_part)
    ):
        return None
    arch_part = _ARCH_ALIASES.get(arch_part, arch_part)
    return (os_part, arch_part, variant_part or _DEFAULT_VARIANT.get(arch_part, ""))


def _platform_part(value: object) -> str | None:
    """*value* lowercased when it is one non-blank platform word, else None."""
    if isinstance(value, str) and _PLATFORM_PART.fullmatch(value):
        return value.lower()
    return None


def _requested_platform(platform: str) -> tuple[str, str, str] | None:
    """A pull's `os/arch[/variant]` as a comparable key, or None when malformed."""
    parts = platform.split("/")
    return _platform_key(*parts) if len(parts) in (2, 3) else None


def _exact_platform_digest(entries: object, wanted: tuple[str, str, str]) -> str | None:
    """The one index entry Docker would pull for *wanted*: None when any entry is
    malformed, none matches, or another of the same os and architecture could."""
    if not isinstance(entries, list):
        return None
    family: set[tuple[tuple[str, str, str], str]] = set()
    for entry in entries:
        descriptor = _descriptor(entry)
        platform = entry.get("platform") if isinstance(entry, dict) else None
        key = _entry_platform(platform) if isinstance(platform, dict) else None
        if descriptor is None or key is None:
            return None
        if key[:2] == wanted[:2]:
            family.add((key, descriptor[0]))
    digests = {digest for _, digest in family}
    if any(key != wanted for key, _ in family) or len(digests) != 1:
        return None
    return digests.pop()


def _entry_platform(platform: dict[str, Any]) -> tuple[str, str, str] | None:
    """An index entry's `platform` object, or an image config, as a comparable key."""
    return _platform_key(
        platform.get("os"), platform.get("architecture"), platform.get("variant")
    )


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
    "ImageMetadata",
    "ImageNotFound",
    "ImageResolveError",
    "ImageMissingError",
    "ImageResolver",
    "ObservedLayerBytes",
    "PullEvidence",
    "RegistryImageResolver",
    "registry_region_for",
    "split_reference",
]
