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


@pytest.mark.parametrize("selection", [{"quote": "hi"}, {"start": 0, "end": 2}])
def test_comment_selection_requires_quote_and_offsets(selection):
    """A text selection has both its original quote and its ordered offsets."""
    from uuid import uuid4

    from ge_api.services.docs_content import CommentIn

    with pytest.raises(ValueError):
        CommentIn(revision_id=uuid4(), body="Question", block_id="intro", **selection)


def test_comment_accepts_page_block_selection_and_reply_anchors():
    """Valid page, block, selection and inherited reply anchors remain available."""
    from uuid import uuid4

    from ge_api.services.docs_content import CommentIn

    base = {"revision_id": uuid4(), "body": "Question"}
    assert CommentIn(**base)
    assert CommentIn(**base, block_id="intro")
    assert CommentIn(**base, block_id="intro", quote="hi", start=0, end=2)
    assert CommentIn(**base, parent_id=uuid4())


@pytest.mark.parametrize(
    "anchor",
    [
        {"block_id": ""},
        {"block_id": "intro", "quote": "", "start": 0, "end": 1},
        {"block_id": "intro", "quote": "x", "start": 2**31, "end": 2**31 + 1},
        {"block_id": "intro", "quote": "x", "start": 0, "end": 2**31},
        {"quote": "x", "start": 0, "end": 1},
        {"parent_id": "00000000-0000-0000-0000-000000000001", "block_id": "intro"},
    ],
)
def test_comment_rejects_unrepresentable_or_conflicting_anchors(anchor):
    """Anchors identify a page, block, selection or inherited reply unambiguously."""
    from uuid import uuid4

    from ge_api.services.docs_content import CommentIn

    with pytest.raises(ValueError):
        CommentIn(revision_id=uuid4(), body="Question", **anchor)


@pytest.mark.parametrize("kind", ["insert", "replace"])
def test_block_proposals_reject_page_position_metadata(kind):
    """Only new-page suggestions may choose a navigation position."""
    from uuid import uuid4

    from ge_api.services.docs_content import ProposalIn

    with pytest.raises(ValueError):
        ProposalIn(
            kind=kind,
            page_id=uuid4(),
            base_revision_id=uuid4(),
            target_block_id="intro",
            blocks=[block()],
            position=1,
        )


@pytest.mark.parametrize("kind", ["image", "divider"])
def test_nontext_blocks_reject_hidden_inline_content(kind):
    """Stored searchable text cannot hide inside a block that renders no text."""
    value = {"id": "nontext", "type": kind, "content": block()["content"]}
    if kind == "image":
        value["props"] = {"url": "/api/ge/docs/images/" + "a" * 64}
    with pytest.raises(ValueError):
        PageIn(slug="guide", title="Guide", blocks=[value])
    value["content"] = []
    assert PageIn(slug="guide", title="Guide", blocks=[value])


@pytest.mark.parametrize("header", ["headerRows", "headerCols"])
def test_table_headers_cannot_exceed_its_dimensions(header):
    """Header counts must describe cells that exist in the stored table."""
    content = {"type": "tableContent", "rows": [{"cells": [[]]}], header: 2}
    with pytest.raises(ValueError):
        PageIn(
            slug="guide",
            title="Guide",
            blocks=[{"id": "table", "type": "table", "content": content}],
        )
    content[header] = 1
    assert PageIn(
        slug="guide",
        title="Guide",
        blocks=[{"id": "table", "type": "table", "content": content}],
    )


def test_table_header_columns_include_merged_and_rowspanned_cells():
    """Header columns count the table grid rather than physical cell objects."""
    from ge_api.services.docs_content import table_text

    assert (
        table_text(
            {
                "type": "tableContent",
                "headerCols": 3,
                "rows": [
                    {
                        "cells": [
                            {
                                "type": "tableCell",
                                "props": {"rowspan": 2, "colspan": 2},
                            },
                            [],
                        ]
                    },
                    {"cells": [[]]},
                ],
            }
        )
        == "\n\n"
    )


def test_table_column_widths_cannot_exceed_logical_grid():
    """Widths may be omitted or partial, but cannot name nonexistent columns."""
    from ge_api.services.docs_content import table_text

    table = {
        "type": "tableContent",
        "rows": [{"cells": [[]]}],
        "columnWidths": [100, 200],
    }
    with pytest.raises(ValueError):
        table_text(table)
    for widths in ([], [None], [100]):
        table["columnWidths"] = widths
        assert table_text(table) == ""
    table["rows"] = [{"cells": [{"type": "tableCell", "props": {"colspan": 2}}]}]
    for widths in ([], [100], [100, None]):
        table["columnWidths"] = widths
        assert table_text(table) == ""
    table["columnWidths"] = [100, 200, 300]
    with pytest.raises(ValueError):
        table_text(table)


@pytest.mark.parametrize("field", ["body", "quote", "block_id"])
@pytest.mark.parametrize("bad", ["\x00", "\ud800"])
def test_comment_rejects_strings_postgres_cannot_store(field, bad):
    """Invalid PostgreSQL text fails validation before a database transaction."""
    from uuid import uuid4

    from ge_api.services.docs_content import CommentIn

    values = {"revision_id": uuid4(), "body": "Question", field: bad}
    with pytest.raises(ValueError):
        CommentIn(**values)


def test_unicode_document_limit_counts_utf8_bytes():
    """Non-ASCII characters consume their UTF-8 bytes, not JSON escape sequences."""
    document = PageIn(slug="guide", title="Guide", blocks=[block("é" * 50_000)])
    assert document.blocks[0]["content"][0]["text"] == "é" * 50_000


@pytest.mark.parametrize("title", [" ", "\t\n"])
def test_page_title_requires_non_whitespace_text(title):
    """Page snapshots reject titles with no visible text."""
    with pytest.raises(ValueError):
        PageIn(slug="guide", title=title)
    assert PageIn(slug="guide", title=" A ").title == " A "


def test_page_source_reference_length_boundary():
    """A reference can contain 1000 characters but no more."""
    ref = "x" * 1000
    assert PageIn(slug="guide", title="Guide", source_refs=[ref]).source_refs == [ref]
    with pytest.raises(ValueError):
        PageIn(slug="guide", title="Guide", source_refs=[ref + "x"])


@pytest.mark.parametrize("field", ["title", "blocks", "source_refs"])
def test_snapshot_rejects_nested_postgres_invalid_text(field):
    """Text and JSON array fields reject NUL before reaching PostgreSQL."""
    body = {"slug": "guide", "title": "Guide", "blocks": [block()]}
    body[field] = {
        "title": "bad\x00text",
        "blocks": [block("bad\x00text")],
        "source_refs": ["bad\x00text"],
    }[field]
    with pytest.raises(ValueError):
        PageIn(**body)


def test_reserved_slug_is_rejected_for_pages_and_new_proposals():
    """The creation route cannot be claimed by either page admission path."""
    from ge_api.services.docs_content import ProposalIn

    with pytest.raises(ValueError):
        PageIn(slug="new", title="Guide")
    with pytest.raises(ValueError):
        ProposalIn(kind="new_page", slug="new", title="Guide", blocks=[block()])


@pytest.mark.parametrize("level", [0, 4, True, "2"])
def test_heading_levels_reject_values_outside_integer_one_to_three(level):
    """Heading metadata cannot request an unsupported or incorrectly typed level."""
    heading = block()
    heading["type"] = "heading"
    heading["props"]["level"] = level
    with pytest.raises(ValueError):
        PageIn(slug="guide", title="Guide", blocks=[heading])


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


def test_new_page_proposal_rejects_an_empty_target_block_id():
    """A new page cannot carry target metadata, including an empty identifier."""
    from ge_api.services.docs_content import ProposalIn

    with pytest.raises(ValueError):
        ProposalIn(
            kind="new_page",
            title="Guide",
            slug="guide",
            blocks=[block()],
            target_block_id="",
        )


@pytest.mark.parametrize(
    ("kind", "name", "value"),
    [
        ("divider", "textColor", "red"),
        ("divider", "backgroundColor", "red"),
        ("divider", "textAlignment", "center"),
        ("codeBlock", "textColor", "red"),
        ("codeBlock", "backgroundColor", "red"),
        ("codeBlock", "textAlignment", "center"),
        ("table", "backgroundColor", "red"),
        ("table", "textAlignment", "center"),
        ("image", "textColor", "red"),
        ("quote", "textAlignment", "center"),
        ("heading", "isToggleable", True),
    ],
)
def test_block_properties_match_the_configured_editor_schema(kind, name, value):
    """Unsupported properties cannot disappear when the editor reloads a block."""
    fixture = Path(__file__).parent / "fixtures/docs-editor-blocknote.json"
    value_block = next(
        item for item in json.loads(fixture.read_text()) if item["type"] == kind
    )
    value_block.setdefault("props", {})[name] = value
    with pytest.raises(ValueError):
        PageIn(slug="guide", title="Guide", blocks=[value_block])


def test_table_colspan_cannot_overlap_an_earlier_rowspan():
    """Merged table cells must not occupy the same logical grid column."""
    first = {"type": "tableCell", "content": [], "props": {}}
    spanning = {"type": "tableCell", "content": [], "props": {"rowspan": 2}}
    overlapping = {"type": "tableCell", "content": [], "props": {"colspan": 2}}
    table = {
        "id": "table",
        "type": "table",
        "content": {
            "type": "tableContent",
            "headerCols": 2,
            "rows": [{"cells": [first, spanning]}, {"cells": [overlapping]}],
        },
    }
    with pytest.raises(ValueError):
        PageIn(slug="guide", title="Guide", blocks=[table])
    overlapping["props"]["colspan"] = 1
    assert PageIn(slug="guide", title="Guide", blocks=[table])


def test_table_rowspan_must_end_within_the_existing_rows():
    """A merged cell cannot extend beyond the final row of its table."""
    cell = {"type": "tableCell", "content": [], "props": {"rowspan": 2}}
    table = {
        "id": "table",
        "type": "table",
        "content": {"type": "tableContent", "rows": [{"cells": [cell]}]},
    }
    with pytest.raises(ValueError):
        PageIn(slug="guide", title="Guide", blocks=[table])
    cell["props"]["rowspan"] = 1
    assert PageIn(slug="guide", title="Guide", blocks=[table])
    cell["props"]["rowspan"] = 2
    table["content"]["rows"].append({"cells": []})
    assert PageIn(slug="guide", title="Guide", blocks=[table])
    cell["props"]["rowspan"] = 3
    with pytest.raises(ValueError):
        PageIn(slug="guide", title="Guide", blocks=[table])


@pytest.mark.parametrize(
    "rows",
    [
        [{"cells": [[], []]}, {"cells": [[]]}],
        [{"cells": [[]]}, {"cells": [[], []]}],
        [{"cells": []}],
        [{"cells": [[], []]}, {"cells": []}],
    ],
)
def test_table_rows_must_cover_the_first_row_width(rows):
    """A table grid cannot contain uncovered or excess cells."""
    from ge_api.services.docs_content import table_text

    with pytest.raises(ValueError):
        table_text({"type": "tableContent", "rows": rows})


def test_table_allows_fully_rowspanned_empty_row():
    """A row with no new cells is valid when earlier spans cover its width."""
    from ge_api.services.docs_content import table_text

    cell = {"type": "tableCell", "props": {"rowspan": 2, "colspan": 2}}
    assert (
        table_text({"type": "tableContent", "rows": [{"cells": [cell]}, {"cells": []}]})
        == ""
    )


def test_deep_python_block_tree_is_rejected_before_serialization():
    """The nesting guard precedes JSON recursion for programmatic inputs."""
    from ge_api.services.docs_content import validate_blocks

    blocks = []
    for index in range(25_000):
        blocks = [{"id": str(index), "type": "paragraph", "children": blocks}]
    with pytest.raises(ValueError, match="nesting"):
        validate_blocks(blocks)


def test_block_count_and_nesting_limits():
    """One thousand blocks and eight block levels are the admitted boundaries."""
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
