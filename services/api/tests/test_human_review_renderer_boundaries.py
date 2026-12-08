"""Credential reconstruction and accepted-attribute parity at shared rendering."""

import base64
import sys
from types import FrameType

import pytest
from human_review_artifact_fixtures import (
    bundle,
    descriptor,
    png_fixture,
    resolved,
)

from ge_api.services import human_review_artifacts as artifacts
from ge_api.services.human_review_renderer import _PassiveHTML


@pytest.mark.parametrize(
    ("markup", "expected", "notices"),
    [
        (
            '<p title="first" title="second" class="kept" aria-label="one" '
            'aria-label="two" data-a="1" data-a="2">Visible</p>',
            '<p title="first" class="kept" aria-label="one" data-a="1">Visible</p>',
            (),
        ),
        (
            '<p title title="retained" aria-label aria-label="kept" '
            'data-flag data-flag="dropped" hidden hidden="dropped">Visible</p>',
            '<p title="retained" aria-label="kept" data-flag="" hidden="">Visible</p>',
            (),
        ),
        (
            '<svg viewbox="url(evil)" viewbox="0 0 10 10" viewbox="1 1 9 9">'
            '<path fill="url(evil)" fill="red" fill="blue"></path></svg>',
            '<svg viewBox="0 0 10 10" '
            'xmlns="http://www.w3.org/2000/svg"><path fill="red"></path></svg>',
            ("Active SVG attributes were removed.",),
        ),
        (
            '<img src="data:image/svg+xml;base64,AAAA" src="pic.png" '
            'src="missing.png" alt="first" alt="second">',
            '<img src="data:image/png;base64,'
            + base64.b64encode(png_fixture()).decode()
            + '" alt="first">',
            ("Unsupported embedded image was removed.",),
        ),
        (
            '<button type="submit" type="reset" disabled hidden>Visible</button>',
            '<button hidden="" type="button" disabled="">Visible</button>',
            (),
        ),
        (
            '<p style="position:evil" style="color:red">Visible</p>',
            '<p style="">Visible</p>',
            ("Unsupported or active CSS declarations were removed.",),
        ),
    ],
)
def test_duplicate_attributes_preserve_accepted_order_and_notices(
    tmp_path, markup, expected, notices
):
    """Track only emitted attribute keys, including rejected values and SVG casing."""
    trial = tmp_path / "trial"
    bundle(trial, revised=markup, extras={"pic.png": png_fixture()})
    prepared = artifacts.prepare_review_artifacts(resolved(trial), descriptor())
    body = prepared.documents["revised"].split("<body>", maxsplit=1)[1]
    assert body == expected + "</body></html>"
    assert prepared.notices == tuple(
        sorted(
            (
                "Source and task labels in authored provenance are claims; "
                "host execution identity is authoritative.",
                *notices,
            )
        )
    )
    assert "missing.png" not in prepared.files


@pytest.mark.parametrize(
    "revised,extras",
    [
        (
            "<style>"
            + "@media screen{" * 320
            + "p{color:red}"
            + "}" * 320
            + "</style><p>Body</p>",
            {},
        ),
        ("<p>Body</p>", {"edits.json": b"[" * 3000 + b"]" * 3000}),
    ],
    ids=["css", "json"],
)
def test_output_nested_past_the_stack_is_a_final_refusal(tmp_path, revised, extras):
    """Recursion has no review reason, so uncaught it would repeat every sweep."""
    trial = tmp_path / "trial"
    bundle(trial, revised=revised, extras=extras)
    css = revised.startswith("<style>")
    previous_limit = sys.getrecursionlimit()
    try:
        if css:
            depth = 0
            frame: FrameType | None = sys._getframe()
            while frame:
                depth += 1
                frame = frame.f_back
            sys.setrecursionlimit(depth + 160)
        with pytest.raises(artifacts.ReviewArtifactError) as refused:
            artifacts.prepare_review_artifacts(resolved(trial), descriptor())
    finally:
        sys.setrecursionlimit(previous_limit)
    assert refused.value.code == "unprocessable_output"
    if css:
        assert isinstance(refused.value.__cause__, RecursionError)
        frames = []
        traceback = refused.value.__cause__.__traceback__
        while traceback:
            frames.append(traceback.tb_frame.f_code.co_name)
            traceback = traceback.tb_next
        assert "_css" in frames


class _UnscannableStack(list):
    """Refuse the membership walk that made crafted nesting quadratic."""

    def __contains__(self, item: object) -> bool:
        """Fail the moment a tag lookup walks the open tags."""
        raise AssertionError(f"walked the open tags looking for {item!r}")


class _PlainEvidence:
    """Carry parser notices and pass text through, for parser-only checks."""

    def __init__(self) -> None:
        """Start with no notices."""
        self.notices: set[str] = set()

    def scrub(self, value: str) -> str:
        """Leave the text as written."""
        return value


def test_tag_lookups_never_walk_the_open_tags() -> None:
    """Matched and unmatched closes keep their output in constant-time lookups."""
    parser = _PassiveHTML(_PlainEvidence(), "revised.html")
    parser.stack = _UnscannableStack()
    parser.feed("<div><p></span>one</p><svg><title>two</title></svg></div></p>")
    body, text = parser.finish()
    assert body == (
        '<div><p>one</p><svg xmlns="http://www.w3.org/2000/svg">'
        "<title>two</title></svg></div>"
    )
    assert text == "one\ntwo"
