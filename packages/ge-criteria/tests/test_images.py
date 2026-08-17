"""Image criteria -- only the gaps rewardkit's two built-ins leave open."""

from __future__ import annotations

import shutil

import pytest
import rewardkit as rk

import ge_criteria  # noqa: F401


def test_blank_canvas_is_detected(workspace):
    """The failure the built-ins miss: right size, right-ish pixels, no content."""
    assert rk.image_not_blank("blank.png")(workspace) is False


def test_rendered_chart_is_not_blank(workspace):
    assert rk.image_not_blank("chart.png")(workspace) is True


def test_tolerance_controls_sensitivity(workspace):
    """The chart's bars cover well under half the canvas, so a high tolerance
    should reject it -- which is how a caller demands a denser render."""
    assert rk.image_not_blank("chart.png", tolerance=0.9)(workspace) is False


def test_identical_images_score_one(workspace):
    assert rk.image_region_similarity("chart.png", "chart.reference.png")(
        workspace
    ) == pytest.approx(1.0)


def test_blank_versus_chart_scores_below_one(workspace):
    score = rk.image_region_similarity("chart.png", "blank.png")(workspace)
    assert 0.0 < score < 1.0


def test_region_crop_isolates_an_area(workspace):
    """The top-left corner is white in both, so the crop scores 1.0 even though
    the whole images differ."""
    score = rk.image_region_similarity("chart.png", "blank.png", box=(0, 0, 20, 20))(
        workspace
    )
    assert score == pytest.approx(1.0)


def test_region_crop_over_content_differs(workspace):
    score = rk.image_region_similarity(
        "chart.png", "blank.png", box=(80, 30, 120, 110)
    )(workspace)
    assert score < 0.5


@pytest.mark.skipif(
    shutil.which("pdftoppm") is None,
    reason="poppler not installed locally; it is present in the verifier image",
)
def test_pdf_page_renders(workspace, tmp_path):
    """Rasterise page 0 and compare it to itself, which must score 1.0."""
    from pdf2image import convert_from_path

    reference = convert_from_path(
        str(workspace / "invoice.pdf"), dpi=100, first_page=1, last_page=1
    )[0]
    reference.save(tmp_path / "page0.png")
    shutil.copy(tmp_path / "page0.png", workspace / "page0.png")

    assert rk.pdf_page_similarity("invoice.pdf", "page0.png", page=0)(
        workspace
    ) == pytest.approx(1.0, abs=0.01)
