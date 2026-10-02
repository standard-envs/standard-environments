"""Read runner image labels through the shared OCI registry reader."""

from ge_core.gcp_batch.registry import (
    ImageMissingError,
    ImageResolveError,
    ImageResolver,
)


async def read_runner_image_labels(
    images: ImageResolver, image: str
) -> dict[str, str] | None:
    """Return OCI config labels, or None when the registry is unreadable."""
    try:
        return await images.labels_for(image)
    except ImageMissingError:
        return {}
    except ImageResolveError:
        return None
