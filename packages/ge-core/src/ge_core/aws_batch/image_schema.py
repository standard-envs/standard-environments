"""Check the AWS runner's schema through the shared OCI registry reader."""
"""229a #7: refuse a runner image whose baked schema label disagrees, the
way `ge_core.gcp_batch.registry` does before launch -- via ECR instead of a
generic OCI registry. 233a adds provenance labels: surfaced, never refused."""

import logging
from collections.abc import Awaitable, Callable

import httpx
from botocore.exceptions import BotoCoreError, ClientError

from ge_core.gcp_batch.manifest import manifest_schema_hash
from ge_core.gcp_batch.registry import ImageResolveError, ImageResolver

logger = logging.getLogger(__name__)


async def check_manifest_schema(images: ImageResolver, image: str) -> None:
    try:
        remote_hash = await images.manifest_schema_hash_for(image)
    except ImageResolveError as exc:
        logger.warning("runner image schema not checked: %s (%s)", image, exc)
        return
BlobFetcher = Callable[[str], Awaitable[bytes]]

#: 233a review #2: transport/credential faults (timeouts, no-route, expired
#: token) must fail open exactly like a missing image, never propagate.
_UNREADABLE: tuple[type[Exception], ...] = (
    httpx.HTTPError,
    ValueError,
    KeyError,
    ClientError,
    BotoCoreError,
)


async def _fetch_url(url: str) -> bytes:
    async with httpx.AsyncClient(timeout=20.0) as http:
        response = await http.get(url)
        response.raise_for_status()
        return response.content


def _split_pinned(image: str) -> tuple[str, str]:
    """`{registry}/{repo}@sha256:...` -> (repo, digest); settings validation
    already guarantees this shape for every configured AWS runner image."""
    path, _, digest = image.rpartition("@")
    _, _, repo = path.partition("/")
    return repo, digest


async def _image_config_labels(
    clients: AwsClients, region: str, image: str, *, fetch: BlobFetcher | None = None
) -> dict[str, str] | None:
    """The image's OCI config `Labels`, or `None` when unreadable -- never
    raises; callers log their own "not checked" warning with context."""
    repo, digest = _split_pinned(image)
    try:
        described = await clients.call(
            "ecr",
            region,
            "batch_get_image",
            repositoryName=repo,
            imageIds=[{"imageDigest": digest}],
            acceptedMediaTypes=[
                "application/vnd.oci.image.manifest.v1+json",
                "application/vnd.docker.distribution.manifest.v2+json",
            ],
        )
        images = described.get("images") or []
        if not images:
            return None
        manifest = json.loads(images[0]["imageManifest"])
        if not isinstance(manifest, dict):
            return None
        config_ref = manifest.get("config")
        config_digest = (
            config_ref.get("digest") if isinstance(config_ref, dict) else None
        )
        if not config_digest:
            return None
        download = await clients.call(
            "ecr",
            region,
            "get_download_url_for_layer",
            repositoryName=repo,
            layerDigest=config_digest,
        )
        blob = await (fetch or _fetch_url)(download["downloadUrl"])
        config = json.loads(blob)
    except _UNREADABLE:
        return None
    # 233a review #2: a malformed/null decoded config must fail open like
    # any other unreadable image, not raise AttributeError on .get().
    if not isinstance(config, dict):
        return None
    inner = config.get("config")
    labels = inner.get("Labels") if isinstance(inner, dict) else None
    return labels if isinstance(labels, dict) else {}


def verify_manifest_schema(labels: dict[str, str] | None, image: str) -> None:
    """Raise `ValueError` when `labels`' `ge.manifest_schema` disagrees with
    this worker; leniently proceed when absent or unreadable (`None`)."""
    if labels is None:
        logger.warning("runner image schema not checked: %s unreadable", image)
        return
    remote_hash = labels.get(MANIFEST_SCHEMA_LABEL)
    if remote_hash is None:
        logger.warning("runner image %s has no manifest schema label", image)
        return
    if remote_hash != manifest_schema_hash():
        raise ValueError(
            f"runner image {image} was built for a different manifest schema; "
            "rebuild it"
        )
    raise ValueError(
        f"runner image {image} was built for a different manifest schema "
        f"(image {remote_hash}, worker {manifest_schema_hash()}); rebuild it: "
        "DOCKER_HOST=ssh://beast make build-batch-runner"
    )


async def check_manifest_schema(
    clients: AwsClients,
    region: str,
    image: str,
    *,
    fetch: BlobFetcher | None = None,
) -> dict[str, str] | None:
    """Raise `ValueError` on a schema mismatch (see `verify_manifest_schema`).
    233a review #1: returns the fetched labels so a caller can reuse them for
    provenance instead of a second ECR round trip."""
    labels = await _image_config_labels(clients, region, image, fetch=fetch)
    verify_manifest_schema(labels, image)
    return labels


async def read_runner_image_labels(
    clients: AwsClients,
    region: str,
    image: str,
    *,
    fetch: BlobFetcher | None = None,
) -> dict[str, str] | None:
    """233a: the raw OCI config labels of `image`, or `None` when unreadable
    -- for provenance surfacing, never a launch decision."""
    return await _image_config_labels(clients, region, image, fetch=fetch)
