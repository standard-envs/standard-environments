"""Check the AWS runner's schema through the shared OCI registry reader."""

import logging

from ge_core.gcp_batch.manifest import manifest_schema_hash
from ge_core.gcp_batch.registry import ImageResolveError, ImageResolver

logger = logging.getLogger(__name__)


async def check_manifest_schema(images: ImageResolver, image: str) -> None:
    try:
        remote_hash = await images.manifest_schema_hash_for(image)
    except ImageResolveError as exc:
        logger.warning("runner image schema not checked: %s (%s)", image, exc)
        return
    if remote_hash is None:
        logger.warning("runner image %s has no manifest schema label", image)
        return
    if remote_hash != manifest_schema_hash():
        raise ValueError(
            f"runner image {image} was built for a different manifest schema; "
            "rebuild it"
        )
