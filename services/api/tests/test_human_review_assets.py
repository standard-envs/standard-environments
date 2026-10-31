"""Focused retained review artifact, passive display or lifecycle contracts."""

import base64

import pytest
from human_review_artifact_fixtures import (
    bundle,
    descriptor,
    png_fixture,
    resolved,
    webp_header,
)

from ge_api.services import human_review_artifacts as review
from ge_api.services import human_review_renderer as renderer
from ge_api.services.human_review_images import raster_dimensions


def test_safe_html_css_svg_and_relative_assets(tmp_path):
    """Reconstructed markup retains passive graphics and local CSS without authored
    authority."""
    trial = tmp_path / "trial"
    markup = """<link rel="stylesheet" href="sheet.css"><style>@import url(https://evil/x);p{color:red}
    @media(max-width:600px){p{font-size:16px}}</style>
    <form action="https://evil"><input name="secret">
    <a href="https://evil" target="_top">Read</a><img src="chart.svg"><img src="https://evil/image">
    <p aria-x"onmouseover="alert(1)" aria-label="Safe">Accessible</p>
    <div hidden>Hidden context</div><details open><summary>Expanded</summary></details>
    <svg viewBox="0 0 10 10" onload="alert(1)"><rect width="5" fill="red"/>
    <foreignObject><div>bad</div></foreignObject>
    <use href="https://evil/svg"/></svg><p onclick="evil()" style="background:url(https://evil);color:blue">Visible</p>
    <script>document.cookie</script><iframe srcdoc="bad"></iframe></form>"""
    extras = {
        "sheet.css": b"p{font-weight:600;background-image:url(https://evil/css)}",
        "chart.svg": (
            b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10">'
            b'<circle r="4"/><script>evil()</script></svg>'
        ),
    }
    bundle(trial, revised=markup, extras=extras)
    prepared = review.prepare_review_artifacts(resolved(trial), descriptor())
    display = prepared.documents["revised"]
    for forbidden in (
        "<script",
        "<iframe",
        "<form",
        "<input",
        "<use",
        "foreignobject",
        "onclick",
        "onmouseover",
        "onload",
        "https://evil",
        "document.cookie",
    ):
        assert forbidden not in display.lower()
    assert 'viewBox="0 0 10 10"' in display
    assert "data:image/svg+xml;base64," in display
    assert "font-weight:600" in display and "@media" in display
    assert 'hidden=""' in display and 'open=""' in display
    assert "chart.svg" in prepared.files and "sheet.css" in prepared.files
    assert (
        prepared.files["chart.svg"].raw_sha256
        != prepared.files["chart.svg"].display_sha256
    )
    assert "default-src &#x27;none&#x27;" in display
    assert prepared.notices


@pytest.mark.parametrize(
    "reference",
    [
        "../secret.svg",
        "/host/private.svg",
        "file:///etc/passwd",
        "a%2fb.svg",
        "a\\b.svg",
    ],
)
def test_asset_references_cannot_escape_root(tmp_path, reference):
    """Unsafe references are visibly unsupported and never opened as host files."""
    trial = tmp_path / "trial"
    bundle(trial, revised=f'<img src="{reference}"><p>Complete</p>')
    prepared = review.prepare_review_artifacts(resolved(trial), descriptor())
    assert "Complete" in prepared.documents["revised"]
    assert "unsafe asset" in " ".join(prepared.notices)
    assert set(prepared.files) == {
        "before.htm",
        "after.htm",
        "edits.json",
        "proof.json",
        "finished.json",
    }


def test_repeated_asset_expansion_is_bounded_while_rendering(tmp_path, monkeypatch):
    """Bound repeated local references before they allocate excessive output."""
    trial = tmp_path / "trial"
    bundle(
        trial,
        revised='<link rel="stylesheet" href="large.css">' * 10,
        extras={"large.css": b"p{color:red}" * 20},
    )
    source = resolved(trial)
    monkeypatch.setattr(renderer, "MAX_DISPLAY_BYTES", 1000)
    with pytest.raises(review.ReviewArtifactError) as error:
        review.prepare_review_artifacts(source, descriptor())
    assert error.value.code == "resource_limit"


@pytest.mark.parametrize(
    "media,payload,expected",
    [
        ("image/png", png_fixture(), (1, 1)),
        (
            "image/gif",
            base64.b64decode(
                "R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"
            ),
            (1, 1),
        ),
        (
            "image/jpeg",
            b"\xff\xd8\xff\xc0\x00\x08\x08\x00\x02\x00\x03\x01\xff\xda",
            (3, 2),
        ),
        ("image/webp", webp_header(3, 2), (3, 2)),
        ("image/webp", webp_header(3, 2, lossy=True), (3, 2)),
        ("image/webp", webp_header(3, 2, extended=True), (3, 2)),
    ],
)
def test_static_raster_header_dimensions(media, payload, expected):
    """PNG, GIF, JPEG and all static WebP header variants supply bounded dimensions."""
    assert raster_dimensions(payload, media) == expected
    with pytest.raises(ValueError):
        raster_dimensions(payload[:10], media)


def test_animated_and_ambiguous_raster_headers_are_refused():
    """Reject animation canvases and conflicting frame headers before publication."""
    png = png_fixture()
    gif = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")
    jpeg = b"\xff\xd8\xff\xc0\x00\x08\x08\x00\x02\x00\x03\x01\xff\xda"
    webp = bytearray(webp_header(3, 2, extended=True))
    webp[20] = 2
    invalid = [
        ("image/png", png[:-12] + b"\0\0\0\0acTL\0\0\0\0" + png[-12:]),
        ("image/png", png[:33] + png[8:33] + png[33:]),
        ("image/gif", gif[:-1] + gif[gif.index(b"\x2c") : -1] + b"\x3b"),
        ("image/jpeg", jpeg[:-2] + jpeg[2:-2] + jpeg[-2:]),
        ("image/webp", bytes(webp)),
    ]
    for media, payload in invalid:
        with pytest.raises(ValueError):
            raster_dimensions(payload, media)


@pytest.mark.parametrize("width,height", [(8193, 1), (4096, 4096)])
def test_raster_declared_dimensions_fail_before_browser_decode(tmp_path, width, height):
    """Small compressed files cannot bypass canvas and pixel limits."""
    trial = tmp_path / "trial"
    bundle(
        trial,
        revised='<img src="large.png">',
        extras={"large.png": png_fixture(width, height)},
    )
    with pytest.raises(review.ReviewArtifactError) as error:
        review.prepare_review_artifacts(resolved(trial), descriptor())
    assert error.value.code == "resource_limit"


def test_unique_raster_pixel_budget_covers_embedded_and_retained_images(
    tmp_path, monkeypatch
):
    """Count identical image bytes once and accumulate distinct canvas budgets."""
    trial = tmp_path / "trial"
    embedded = base64.b64encode(png_fixture()).decode()
    bundle(
        trial,
        revised=f'<img src="one.png"><img src="data:image/png;base64,{embedded}">',
        extras={"one.png": png_fixture()},
    )
    source = resolved(trial)
    monkeypatch.setattr(renderer, "MAX_TOTAL_RASTER_PIXELS", 1)
    prepared = review.prepare_review_artifacts(source, descriptor())
    assert prepared.documents["revised"].count("data:image/png;base64,") == 2
    bundle(
        trial,
        revised='<img src="one.png"><img src="two.png">',
        extras={"one.png": png_fixture(), "two.png": png_fixture(2, 1)},
    )
    with pytest.raises(review.ReviewArtifactError) as error:
        review.prepare_review_artifacts(source, descriptor())
    assert error.value.code == "resource_limit"


@pytest.mark.parametrize("asset", ["raster", "svg"])
def test_repeated_assets_fit_exact_shared_cap_without_double_counting(
    tmp_path, monkeypatch, asset
):
    """Every emitted URI counts once, including SVG's temporary sanitized bytes."""
    trial = tmp_path / "trial"
    name = "plot.png" if asset == "raster" else "plot.svg"
    payload = (
        png_fixture()
        if asset == "raster"
        else b'<svg><title>A &amp; B</title><rect width="1"/></svg>'
    )
    markup = f'<img src="{name}"><img src="{name}">'
    bundle(trial, original=markup, revised=markup, extras={name: payload})
    source = resolved(trial)
    expected = review.prepare_review_artifacts(source, descriptor())
    cap = sum(len(document.encode()) for document in expected.documents.values())
    monkeypatch.setattr(renderer, "MAX_DISPLAY_BYTES", cap)
    prepared = review.prepare_review_artifacts(source, descriptor())
    assert prepared.model_dump(mode="json") == expected.model_dump(mode="json")
    assert (
        sum(document.count(";base64,") for document in prepared.documents.values()) == 4
    )
    monkeypatch.setattr(renderer, "MAX_DISPLAY_BYTES", cap - 1)
    with pytest.raises(review.ReviewArtifactError) as error:
        review.prepare_review_artifacts(source, descriptor())
    assert error.value.code == "resource_limit"


@pytest.mark.parametrize("asset", ["raster", "svg"])
def test_asset_uri_capacity_is_checked_before_base64_conversion(
    tmp_path, monkeypatch, asset
):
    """An asset that cannot fit is refused before creating its expanded data URI."""
    trial = tmp_path / "trial"
    name = "plot.png" if asset == "raster" else "plot.svg"
    payload = (
        png_fixture()
        if asset == "raster"
        else b"<svg><text>" + b"a" * 200 + b"</text></svg>"
    )
    bundle(trial, original="", revised=f'<img src="{name}">', extras={name: payload})
    source = resolved(trial)
    expected = review.prepare_review_artifacts(source, descriptor())
    prefix = (
        expected.documents["original"].split("<body>", maxsplit=1)[0]
        + "<body></body></html>"
    )
    monkeypatch.setattr(
        renderer,
        "MAX_DISPLAY_BYTES",
        3 * len(prefix.encode()) + len("<pre></pre>") + 30,
    )
    encode = renderer.base64.b64encode
    encoded = []

    def counted_encode(value, *args, **kwargs):
        """Observe conversions while preserving complete encoder behavior."""
        encoded.append(value)
        return encode(value, *args, **kwargs)

    monkeypatch.setattr(renderer.base64, "b64encode", counted_encode)
    with pytest.raises(review.ReviewArtifactError) as error:
        review.prepare_review_artifacts(source, descriptor())
    assert error.value.code == "resource_limit"
    assert encoded == []


def test_nested_svg_assets_cannot_recurse_into_image_references(tmp_path):
    """SVG scratch output shares its local cap and cannot open nested image assets."""
    trial = tmp_path / "trial"
    svg = (
        b'<svg><svg><title>Nested</title><image href="missing.svg"/>'
        b'<img src="missing.svg"/><rect width="1"/></svg></svg>'
    )
    bundle(trial, revised='<img src="plot.svg">', extras={"plot.svg": svg})
    prepared = review.prepare_review_artifacts(resolved(trial), descriptor())
    uri = (
        prepared.documents["revised"]
        .split('src="', maxsplit=1)[1]
        .split('"', maxsplit=1)[0]
    )
    rendered = base64.b64decode(uri.split(",", maxsplit=1)[1]).decode()
    assert rendered.count("<svg ") == 2
    assert "<title>Nested</title>" in rendered
    assert "missing.svg" not in rendered
    assert "missing.svg" not in prepared.files
