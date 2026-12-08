"""Passive rendering at image, stylesheet and markup boundaries."""

import pytest

from ge_api.services import human_review_renderer as renderer
from ge_api.services.human_review_contract import (
    ReviewArtifactError,
    review_relative_path,
)


class _Evidence:
    """Provide only local assets and a deterministic credential scrubber."""

    def __init__(self, files=None):
        """Keep asset bytes by relative path and collect notices."""
        self.files = files or {}
        self.notices = set()

    def scrub(self, text):
        """Remove the credential marker wherever it occurs."""
        return text.replace("secret", "[redacted]")

    def relative(self, path):
        """Apply the same relative path validation as production."""
        return review_relative_path(path)

    def read(self, path):
        """Read only the requested file, refusing missing or unreadable assets."""
        if path == "docs/broken.png":
            raise ReviewArtifactError("unavailable_artifacts", "unavailable")
        if path not in self.files:
            raise ReviewArtifactError("missing_output", "missing")
        return self.files[path]

    def text(self, path):
        """Decode the requested asset as UTF-8."""
        try:
            return self.read(path).decode()
        except UnicodeDecodeError as exc:
            raise ReviewArtifactError("invalid_encoding", "invalid UTF-8") from exc

    def record(self, path, source, rendered):
        """Record only an existing local file and its actual bytes."""
        assert self.files[path] == source
        assert rendered


def test_raster_signatures_and_scrubbed_image_refusal():
    """Recognize supported raster bytes, and never embed scrubbed credentials."""
    assert renderer._raster_type(b"\xff\xd8\xffrest") == "image/jpeg"
    assert renderer._raster_type(b"GIF89arest") == "image/gif"
    assert renderer._raster_type(b"RIFF1234WEBPrest") == "image/webp"
    assert renderer._raster_type(b"RIFF1234WAVExxxx") is None
    with pytest.raises(ReviewArtifactError) as refused:
        renderer._data_image(b"GIF89asecret", _Evidence())
    assert refused.value.code == "scrubbed_asset"


def test_asset_rethrows_unavailable_and_rejects_invalid_svg():
    """An unavailable file propagates its error; malformed SVG bytes are omitted."""
    evidence = _Evidence({"docs/image.svg": b"\xff"})
    with pytest.raises(ReviewArtifactError) as refused:
        renderer._asset(evidence, "docs/revised.html", "broken.png")
    assert refused.value.code == "unavailable_artifacts"
    assert renderer._asset(evidence, "docs/revised.html", "image.svg") is None
    assert "Unsupported embedded image was removed." in evidence.notices


def test_css_rejects_unsafe_or_unclosed_syntax():
    """Unsafe escapes, trailing junk and unclosed rules do not survive."""
    notices: set[str] = set()
    assert renderer._css("p{color:red}\\", notices) == ""
    assert "Unsupported stylesheet syntax was removed." in notices
    notices.clear()
    assert renderer._css("p{color:red} junk", notices) == "p{color:red}"
    assert "Unsupported stylesheet syntax was removed." in notices
    notices.clear()
    assert renderer._css("p{color:red", notices) == ""
    assert "Malformed stylesheet rule was removed." in notices
    assert renderer._css_declarations("; color:red; ;", set()) == "color:red"


def test_parser_removes_unsafe_stylesheet_head_and_unclosed_markup():
    """Ignore remote CSS and head content, then close remaining body tags."""
    evidence = _Evidence()
    parser = renderer._PassiveHTML(evidence, "docs/revised.html")
    parser.feed(
        '<head><link rel="stylesheet" href="https://evil/x.css"><p>hidden</p></head><body><p>visible'
    )
    body, text = parser.finish()
    assert body == "<p>visible</p>"
    assert text == "visible"
    assert "Remote or unsafe stylesheet was removed." in evidence.notices


def test_parser_drops_nested_active_tags_and_propagates_stylesheet_errors():
    """Nested active content remains dropped and unavailable stylesheets propagate."""
    evidence = _Evidence()
    parser = renderer._PassiveHTML(evidence, "docs/revised.html")
    parser.handle_starttag("iframe", [])
    parser.handle_starttag("iframe", [])
    parser.handle_endtag("iframe")
    parser.handle_data("hidden")
    parser.handle_endtag("iframe")
    parser.handle_starttag("title", [])
    parser.handle_starttag("b", [])
    parser.handle_data("heading")
    parser.handle_endtag("title")
    assert parser.finish() == ("", "")
    assert parser.html_title == ["heading"]
    with pytest.raises(ReviewArtifactError) as refused:
        parser.handle_starttag("link", [("rel", "stylesheet"), ("href", "broken.png")])
    assert refused.value.code == "unavailable_artifacts"


def test_svg_text_read_propagates_unavailable_error():
    """An SVG read error other than invalid encoding is not disguised as an image."""

    class BrokenText(_Evidence):
        """Expose SVG bytes but fail when the same asset is decoded."""

        def text(self, path):
            """Refuse the exact asset whose bytes were fetched."""
            assert path == "docs/image.svg"
            raise ReviewArtifactError("unavailable_artifacts", "unavailable")

    evidence = BrokenText({"docs/image.svg": b"<svg></svg>"})
    with pytest.raises(ReviewArtifactError) as refused:
        renderer._asset(evidence, "docs/revised.html", "image.svg")
    assert refused.value.code == "unavailable_artifacts"
