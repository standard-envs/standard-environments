"""Image criteria -- only what rewardkit's built-ins do not already cover.

Rewardkit ships ``image_similarity`` (whole-image pixel ratio) and
``image_size_equals``. Those two answer most image questions, so this module is
deliberately small. What they cannot answer:

- **Did the render actually produce anything?** A chart that saved as a blank
  canvas has the right dimensions and can score well against a mostly-white
  reference. Blankness needs its own check.
- **Is the right part right?** Whole-image similarity is dominated by
  background. Comparing a crop is how you grade the plot area and ignore the
  margins.
- **Does the PDF look right?** A PDF's text can be correct while its layout is
  broken; that only shows up once a page is rasterised.
"""

from __future__ import annotations

from pathlib import Path

from rewardkit import criterion

from ._evidence import private_temp_dir
from ._missing import missing_artifact_fails
from ._sheets import Resolver, resolve_artifact, resolve_reference


class ImageError(ValueError):
    """Raised when an image or page cannot be read."""


def _open(workspace: Path, path: str, resolver: Resolver | None = None):
    """Open *path* as RGB, found by *resolver* (the agent's output by default)."""
    from PIL import Image

    resolve = resolve_artifact if resolver is None else resolver
    with resolve(workspace, path) as artifact, Image.open(artifact.stream()) as img:
        return img.convert("RGB")


def _similarity(first, second) -> float:
    """Mean per-channel closeness of two images, in [0, 1].

    The second image is resized to the first when they differ, so a correct
    render at the wrong scale still scores well; assert exact dimensions with
    rewardkit's ``image_size_equals`` when scale matters.
    """
    from PIL import Image, ImageChops

    if first.size != second.size:
        second = second.resize(first.size, Image.Resampling.BILINEAR)

    diff = ImageChops.difference(first, second)
    pixels = diff.width * diff.height * len(diff.getbands())
    if not pixels:
        return 0.0
    total = sum(
        value * count
        for band in diff.split()
        for value, count in enumerate(band.histogram())
    )
    return 1.0 - (total / (pixels * 255))


@criterion(description="{path} is not blank", shared=True)
@missing_artifact_fails
def image_not_blank(workspace: Path, path: str, tolerance: float = 0.01) -> bool:
    """Check that an image has visible content rather than one flat color.

    Args:
        tolerance: Fraction of pixels that must differ from the most common
            color. The default 1% clears anti-aliasing noise while still
            catching a canvas that only holds a background and an axis frame.
    """
    image = _open(workspace, path)
    colors = image.getcolors(maxcolors=image.width * image.height)
    if not colors:
        return True  # Too many distinct colors to enumerate: certainly not blank.

    total = image.width * image.height
    dominant = max(count for count, _ in colors)
    return (total - dominant) / total > tolerance


@criterion(description="{path} region {box} similar to {expected_path}", shared=True)
@missing_artifact_fails
def image_region_similarity(
    workspace: Path,
    path: str,
    expected_path: str,
    box: tuple[int, int, int, int] | None = None,
) -> float:
    """Score similarity between a crop of two images.

    Args:
        box: ``(left, top, right, bottom)`` in pixels, applied to both images.
            ``None`` compares them whole, which makes this a drop-in that
            tolerates a size mismatch where the built-in does not.

    Returns the similarity ratio directly, as partial credit.
    """
    actual = _open(workspace, path)
    expected = _open(workspace, expected_path, resolve_reference)

    if box is not None:
        region = tuple(box)
        if len(region) != 4:
            raise ImageError(f"box must be (left, top, right, bottom), got {box!r}")
        actual = actual.crop(region)
        expected = expected.crop(region)

    return _similarity(actual, expected)


@criterion(description="{path} page {page} renders like {expected_path}", shared=True)
@missing_artifact_fails
def pdf_page_similarity(
    workspace: Path,
    path: str,
    expected_path: str,
    page: int = 0,
    dpi: int = 100,
) -> float:
    """Rasterise a PDF page and score it against a reference image.

    Catches layout regressions that text extraction cannot see: overlapping
    elements, a chart that failed to embed, a table that overflowed its page.

    Args:
        page: Zero-based page index.
        dpi: Render resolution. 100 is enough to see layout while staying
            fast; raise it only when grading fine detail.

    Requires poppler (``pdftoppm``) on PATH -- it is installed in the platform
    verifier image.
    """
    from pdf2image import convert_from_path

    with (
        resolve_artifact(workspace, path) as artifact,
        private_temp_dir() as temp_dir,
    ):
        copy = artifact.temp_copy(temp_dir)
        pages = convert_from_path(
            copy, dpi=dpi, first_page=page + 1, last_page=page + 1
        )
    if not pages:
        raise ImageError(f"{path} has no page at index {page}")

    return _similarity(
        pages[0].convert("RGB"), _open(workspace, expected_path, resolve_reference)
    )


__all__ = [
    "image_not_blank",
    "image_region_similarity",
    "pdf_page_similarity",
]
