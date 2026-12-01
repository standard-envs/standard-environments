"""An Update at its edges: a superseded version, the image each side binds, an edit both
sides made, and a version the owner may only view."""

from __future__ import annotations

from ge_api.db.tables import EnvironmentImage
from ge_core.models.catalog import ImageDigestSource, ImageOrigin

IMAGES = ("python:3.12-slim", "debian:12-slim")


async def _image(session, reference: str, digit: str) -> EnvironmentImage:
    """The registry image *reference* names, as an import stores it."""
    name, tag = reference.split(":")
    image = EnvironmentImage(
        reference=reference,
        repository=f"us-docker.pkg.dev/ge/central/{name}",
        registry_host="us-docker.pkg.dev",
        tag=tag,
        resolved_digest="sha256:" + digit * 64,
        digest_source=ImageDigestSource.REGISTRY_DIGEST,
        image_origin=ImageOrigin.IMPORTED,
    )
    session.add(image)
    await session.flush()
    return image
