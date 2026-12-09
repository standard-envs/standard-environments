"""Documentation content admission and collection budgets, without stored rows."""

from uuid import uuid4

import pytest
from docs_unit_support import image_block

from ge_api.services import docs_collections, docs_content


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("text", "inline array"),
        ([7], "invalid inline content"),
        ([{"type": "text", "text": 5}], "invalid text span"),
        (
            [{"type": "text", "text": "a", "styles": {"bold": "yes"}}],
            "unsupported text style",
        ),
        (
            [{"type": "link", "href": "javascript:alert(1)", "content": []}],
            "unsupported inline",
        ),
        ([{"type": "audio"}], "unsupported inline content"),
    ],
)
def test_inline_text_admits_only_supported_spans(content: object, message: str) -> None:
    """Only text and safe link spans are readable, and each other shape is refused."""
    with pytest.raises(ValueError, match=message):
        docs_content.inline_text(content)


def test_inline_text_reads_text_styles_and_links() -> None:
    """A styled span and a safe link read as their text, in order."""
    content = [
        {"type": "text", "text": "a", "styles": {"bold": True, "textColor": "red"}},
        {
            "type": "link",
            "href": "https://example.test",
            "content": [{"type": "text", "text": "b"}],
        },
    ]
    assert docs_content.inline_text(content) == "ab"


def test_inline_text_refuses_a_link_holding_a_link() -> None:
    """A link may carry text spans only."""
    with pytest.raises(ValueError, match="links may contain text only"):
        docs_content.inline_text(
            [
                {
                    "type": "link",
                    "href": "https://example.test",
                    "content": [{"type": "link", "href": "https://x.test"}],
                }
            ]
        )


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("rows", "invalid table content"),
        ({"type": "tableContent", "rows": []}, "1 to 200 rows"),
        (
            {"type": "tableContent", "rows": [{"cells": []}], "columnWidths": [0]},
            "column widths",
        ),
        (
            {"type": "tableContent", "rows": [{"cells": []}], "headerRows": True},
            "table headers",
        ),
        (
            {"type": "tableContent", "rows": [{"cells": {}, "x": 1}]},
            "invalid table row",
        ),
        (
            {
                "type": "tableContent",
                "rows": [{"cells": [{"type": "tableCell", "props": []}]}],
            },
            "cell properties",
        ),
    ],
)
def test_table_text_refuses_an_unsupported_table(content: object, message: str) -> None:
    """Each malformed table shape is refused with its own reason."""
    with pytest.raises(ValueError, match=message):
        docs_content.table_text(content)


def test_table_text_refuses_a_cell_of_another_shape() -> None:
    """A cell object must name its own type and no field outside it."""
    with pytest.raises(ValueError, match="invalid table cell"):
        docs_content.table_text(
            {
                "type": "tableContent",
                "rows": [{"cells": [{"type": "paragraph", "content": []}]}],
            }
        )


def test_table_text_reads_cell_text() -> None:
    """A table's inline cells read as their text, in row order."""
    content = {
        "type": "tableContent",
        "rows": [
            {"cells": [[{"type": "text", "text": "a"}]]},
            {
                "cells": [
                    {"type": "tableCell", "content": [{"type": "text", "text": "b"}]}
                ]
            },
        ],
    }
    assert docs_content.table_text(content) == "a\nb"


@pytest.mark.parametrize(
    ("block", "message"),
    [
        (
            {"id": "a", "type": "paragraph", "props": {}, "content": [], "extra": 1},
            "unsupported block fields",
        ),
        (
            {"id": "a", "type": "nope", "props": {}, "content": []},
            "unsupported block type",
        ),
        (
            {"id": "a", "type": "paragraph", "props": [], "content": []},
            "invalid block properties",
        ),
        (
            {
                "id": "a",
                "type": "paragraph",
                "props": {"textColor": "nope"},
                "content": [],
            },
            "unsupported block property",
        ),
        (
            {"id": "b", "type": "image", "props": {}, "content": []},
            "must use uploaded documentation assets",
        ),
    ],
)
def test_validate_blocks_refuses_each_unsupported_shape(
    block: dict[str, object], message: str
) -> None:
    """Each unsupported block field, type, property or media URL is refused."""
    with pytest.raises(ValueError, match=message):
        docs_content.validate_blocks([block])


def test_validate_blocks_reads_an_uploaded_image() -> None:
    """An image naming its uploaded digest is admitted."""
    assert docs_content.validate_blocks([image_block("a" * 64)])[0]["type"] == "image"


def test_a_rejection_reason_must_explain_itself() -> None:
    """A blank rejection reason is refused and a real one kept as typed."""
    with pytest.raises(ValueError, match="needs an explanation"):
        docs_content.RejectIn(reason="   ")
    assert docs_content.RejectIn(reason=" too thin ").reason == " too thin "


def test_bounded_ids_stops_before_the_byte_budget_and_keeps_one_item() -> None:
    """A collection keeps whole items up to its budget and always one."""
    first, second = uuid4(), uuid4()
    budget = docs_collections.COLLECTION_BYTE_BUDGET
    assert docs_collections.bounded_ids([(first, budget // 2), (second, budget)]) == [
        first
    ]
    assert docs_collections.bounded_ids([(first, budget * 2)]) == [first]
