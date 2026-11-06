"""Documentation content validation contracts."""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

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


@pytest.mark.parametrize("content", [None, 42])
def test_malformed_link_content_is_a_validation_error(content):
    """Malformed JSON link payloads produce document validation errors."""
    paragraph = block()
    paragraph["content"] = [{"type": "link", "href": "/docs", "content": content}]
    with pytest.raises(ValidationError):
        PageIn(slug="guide", title="Guide", blocks=[paragraph])


@pytest.mark.parametrize("kind", [[], {}])
def test_unhashable_block_types_are_validation_errors(kind):
    """Array and object block types are invalid document inputs."""
    paragraph = block()
    paragraph["type"] = kind
    with pytest.raises(ValidationError):
        PageIn(slug="guide", title="Guide", blocks=[paragraph])


@pytest.mark.parametrize("href", ["/\\evil.example/path", "//outside.example/path"])
def test_unsafe_relative_links_are_rejected(href):
    """Network-path and backslash links cannot masquerade as local links."""
    from ge_api.services.docs_content import safe_link

    assert not safe_link(href)


def test_safe_local_web_and_mail_links_are_accepted():
    """The link policy still accepts supported navigable destinations."""
    from ge_api.services.docs_content import safe_link

    assert all(
        safe_link(link)
        for link in ("/guide", "#part", "https://example.org", "mailto:a@example.org")
    )


@pytest.mark.parametrize("body", [" ", "\t\n"])
def test_blank_comment_and_rejection_are_invalid(body):
    """Contribution contracts refuse whitespace-only user-authored text."""
    from uuid import uuid4

    from ge_api.services.docs_content import CommentIn, RejectIn

    with pytest.raises(ValueError):
        CommentIn(revision_id=uuid4(), body=body)
    with pytest.raises(ValueError):
        RejectIn(reason=body)


@pytest.mark.parametrize(("start", "end"), [(1, None), (None, 1), (2, 2), (3, 2)])
def test_comment_offsets_are_a_complete_ordered_range(start, end):
    """Selections must provide both offsets with a nonempty forward range."""
    from uuid import uuid4

    from ge_api.services.docs_content import CommentIn

    with pytest.raises(ValueError):
        CommentIn(revision_id=uuid4(), body="Question", start=start, end=end)


def test_snapshot_targets_require_unique_keys_and_existing_blocks():
    """Targets may name an existing block or the page, never a missing anchor."""
    for targets in (
        [{"key": "a", "block_id": "missing"}],
        [{"key": "a"}, {"key": "a", "block_id": "intro"}],
    ):
        with pytest.raises(ValueError):
            PageIn(slug="guide", title="Guide", blocks=[block()], targets=targets)
    assert PageIn(
        slug="guide",
        title="Guide",
        blocks=[block()],
        targets=[{"key": "a", "block_id": "intro"}, {"key": "b"}],
    )


def test_proposal_kind_requires_its_own_metadata():
    """New pages and block suggestions admit only their corresponding fields."""
    from uuid import uuid4

    from ge_api.services.docs_content import ProposalIn

    page, revision = uuid4(), uuid4()
    base = {"blocks": [block()]}
    assert ProposalIn(kind="new_page", title="Guide", slug="guide", **base)
    assert ProposalIn(
        kind="insert",
        page_id=page,
        base_revision_id=revision,
        target_block_id="intro",
        **base,
    )
    for values in (
        {"kind": "new_page", "title": "Guide", "slug": "guide", "page_id": page},
        {"kind": "insert", "page_id": page, "base_revision_id": revision},
        {
            "kind": "replace",
            "page_id": page,
            "base_revision_id": revision,
            "target_block_id": "intro",
            "title": "extra",
        },
    ):
        with pytest.raises(ValueError):
            ProposalIn(**values, **base)


def test_block_count_and_nesting_limits():
    """One thousand blocks and eight nested levels are the admitted boundaries."""
    from ge_api.services.docs_content import validate_blocks

    assert len(validate_blocks([block(key=f"b{i}") for i in range(1000)])) == 1000
    with pytest.raises(ValueError):
        validate_blocks([block(key=f"b{i}") for i in range(1001)])
    root = block(key="root")
    cursor = root
    for i in range(7):
        child = block(key=f"nested{i}")
        cursor["children"] = [child]
        cursor = child
    assert validate_blocks([root])
    cursor["children"] = [block(key="too-deep")]
    with pytest.raises(ValueError):
        validate_blocks([root])


def test_document_serialized_size_limit():
    """The 256000-byte serialized ceiling includes the full block envelope."""
    from ge_api.services.docs_content import validate_blocks

    value = block(text="")
    overhead = len(json.dumps([value]).encode())
    value["content"][0]["text"] = "x" * (256000 - overhead)
    assert validate_blocks([value])
    value["content"][0]["text"] += "x"
    with pytest.raises(ValueError):
        validate_blocks([value])


def test_blank_rejection_reason_is_invalid():
    """A rejection requires a nonblank reason at the typed boundary."""
    from ge_api.services.docs_content import RejectIn

    with pytest.raises(ValueError):
        RejectIn(reason="   ")


@pytest.mark.parametrize("color", ["red", "default", "invalid-color"])
def test_color_palette_matches_blocks_inline_text_and_table_cells(color):
    """The same supported palette applies throughout an editor snapshot."""
    from ge_api.services.docs_content import validate_blocks

    paragraph = block() | {"props": {"textColor": color}}
    inline = block() | {
        "content": [{"type": "text", "text": "x", "styles": {"backgroundColor": color}}]
    }
    table = {
        "id": "table",
        "type": "table",
        "content": {
            "type": "tableContent",
            "rows": [
                {
                    "cells": [
                        {
                            "type": "tableCell",
                            "props": {"textColor": color},
                            "content": [],
                        }
                    ]
                }
            ],
        },
    }
    for value in (paragraph, inline, table):
        if color == "invalid-color":
            with pytest.raises(ValueError):
                validate_blocks([value])
        else:
            assert validate_blocks([value])
