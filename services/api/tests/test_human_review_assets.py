"""Focused retained review artifact, passive display or lifecycle contracts."""

import base64

import pytest
from human_review_artifact_fixtures import (
    bundle,
    descriptor,
    resolved,
)

from ge_api.services import human_review_artifacts as review


@pytest.mark.parametrize(
    "markup,notice",
    [
        ('<img src="gone.png"><p>Body</p>', "A local asset the output never wrote"),
        ('<link rel="stylesheet" href="gone.css"><p>Body</p>', "A local asset"),
        ('<img src="icon.bmp"><p>Body</p>', "Unsupported embedded image"),
        ('<img src="bad.svg"><p>Body</p>', "Unsupported embedded image"),
        ('<link rel="stylesheet" href="bad.css"><p>Body</p>', "Unsupported stylesheet"),
        (
            '<img src="data:image/png;base64,iVBORw0KGgo"><p>Body</p>',
            "Unsupported embedded image",
        ),
        (
            '<img src="data:image/png;base64,bm90IGFuIGltYWdl"><p>Body</p>',
            "Unsupported embedded image",
        ),
    ],
)
def test_unusable_local_asset_is_removed_with_a_notice(tmp_path, markup, notice):
    """One broken reference costs that asset, never the candidate's whole document."""
    trial = tmp_path / "trial"
    extras = {
        "icon.bmp": b"BM not a passive raster",
        "bad.svg": b"\xff\xfe not text",
        "bad.css": b"\xff\xfe not text",
    }
    bundle(trial, revised=markup, extras=extras)
    prepared = review.prepare_review_artifacts(resolved(trial), descriptor())
    assert "<p>Body</p>" in prepared.documents["revised"]
    assert "src=" not in prepared.documents["revised"]
    assert any(item.startswith(notice) for item in prepared.notices)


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
