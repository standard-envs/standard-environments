"""229a #7: refuse a runner image whose baked schema label disagrees, the
way `ge_core.gcp_batch.registry` does before launch -- via ECR instead of a
generic OCI registry."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable

import httpx
from botocore.exceptions import ClientError

from ge_core.aws_batch.client import AwsClients
from ge_core.gcp_batch.manifest import MANIFEST_SCHEMA_LABEL, manifest_schema_hash

logger = logging.getLogger(__name__)

BlobFetcher = Callable[[str], Awaitable[bytes]]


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


async def check_manifest_schema(
    clients: AwsClients,
    region: str,
    image: str,
    *,
    fetch: BlobFetcher = _fetch_url,
) -> None:
    """Raise `ValueError` when the image's `ge.manifest_schema` OCI config
    label disagrees with this worker; leniently proceed when unreadable."""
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
            logger.warning("runner image schema not checked: %s not in ECR", image)
            return
        manifest = json.loads(images[0]["imageManifest"])
        config_digest = manifest.get("config", {}).get("digest")
        if not config_digest:
            logger.warning("runner image schema not checked: %s has no config", image)
            return
        download = await clients.call(
            "ecr",
            region,
            "get_download_url_for_layer",
            repositoryName=repo,
            layerDigest=config_digest,
        )
        blob = await fetch(download["downloadUrl"])
        config = json.loads(blob)
    except (httpx.HTTPError, ValueError, KeyError, ClientError) as exc:
        logger.warning("runner image schema not checked: %s (%s)", image, exc)
        return
    remote_hash = config.get("config", {}).get("Labels", {}).get(MANIFEST_SCHEMA_LABEL)
    if remote_hash is None:
        logger.warning(
            "runner image %s has no ge.manifest_schema label; assuming a "
            "pre-229a image and proceeding",
            image,
        )
        return
    if remote_hash == manifest_schema_hash():
        return
    raise ValueError(
        f"runner image {image} was built for a different manifest schema "
        f"(image {remote_hash}, worker {manifest_schema_hash()}); rebuild it: "
        "DOCKER_HOST=ssh://beast make build-batch-runner"
    )
