"""Documentation content validation contracts."""

import json
from pathlib import Path

import pytest

from ge_api.services.docs_content import PageIn


def block(text="Original instructions", key="intro"):
    """Use the actual BlockNote paragraph shape rather than a text-only fixture."""
    return {
        "id": key,
        "type": "paragraph",
        "props": {
            "textColor": "default",
            "backgroundColor": "default",
            "textAlignment": "left",
        },
        "content": [{"type": "text", "text": text, "styles": {}}],
        "children": [],
    }


@pytest.mark.parametrize(
    "bad",
    [
        [{"id": "x", "type": "rawHtml", "content": "<script>"}],
        [block(), block()],
        [{"id": "x", "type": "image", "props": {"url": "https://external.test/track"}}],
        [
            {
                "id": "x",
                "type": "paragraph",
                "content": [
                    {"type": "link", "href": "javascript:alert(1)", "content": []}
                ],
            }
        ],
    ],
)
def test_blocknote_rejects_unsafe_or_ambiguous_content(bad):
    """Stored content has unique stable anchors and cannot embed unsafe destinations."""
    with pytest.raises(ValueError):
        PageIn(slug="guide", title="Guide", blocks=bad)


def test_real_blocknote_editor_fixture_round_trips():
    """Every configured editor block validates with actual BlockNote serialization."""
    fixture = Path(__file__).parent / "fixtures/docs-editor-blocknote.json"
    blocks = json.loads(fixture.read_text())
    document = PageIn(
        slug="editor-fixture",
        title="Editor fixture",
        blocks=blocks,
        targets=[{"key": "whole-page", "block_id": None}],
    )
    assert document.blocks == blocks
