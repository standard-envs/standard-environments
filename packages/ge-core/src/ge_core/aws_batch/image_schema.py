"""Check runner schema and read provenance through the shared OCI registry reader."""

import logging

from ge_core.gcp_batch.manifest import MANIFEST_SCHEMA_LABEL, manifest_schema_hash
from ge_core.gcp_batch.registry import ImageResolveError, ImageResolver

logger = logging.getLogger(__name__)


async def read_runner_image_labels(
    images: ImageResolver, image: str
) -> dict[str, str] | None:
    """Return OCI config labels, or None when the registry is unreadable."""
    try:
        return await images.labels_for(image)
    except ImageResolveError:
        return None


def verify_manifest_schema(labels: dict[str, str] | None, image: str) -> None:
    """Refuse a proven schema mismatch; allow missing or unreadable labels."""
    if labels is None:
        logger.warning("runner image schema not checked: %s unreadable", image)
        return
    remote_hash = labels.get(MANIFEST_SCHEMA_LABEL)
    if remote_hash is None:
        logger.warning("runner image %s has no manifest schema label", image)
        return
    local_hash = manifest_schema_hash()
    if remote_hash != local_hash:
        raise ValueError(
            f"runner image {image} was built for a different manifest schema "
            f"(image {remote_hash}, worker {local_hash}); rebuild it: "
            "DOCKER_HOST=ssh://beast make build-batch-runner"
        )


async def check_manifest_schema(
    images: ImageResolver, image: str
) -> dict[str, str] | None:
    """Check schema and return the same labels for provenance without another read."""
    labels = await read_runner_image_labels(images, image)
    verify_manifest_schema(labels, image)
    return labels
