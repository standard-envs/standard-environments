"""Typed documentation snapshots and bounded BlockNote content validation."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

MEDIA_PATH = re.compile(r"^/api/ge/docs/(images|videos)/([a-f0-9]{64})$")
#: Each media block type and the upload route its url must name.
MEDIA_ROUTES = {"image": "images", "video": "videos"}
SLUG = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
RESERVED_SLUGS = frozenset({"new"})
MAX_COMMENT_OFFSET = 2_147_483_647
COLORS = frozenset(
    {
        "default",
        "gray",
        "brown",
        "red",
        "orange",
        "yellow",
        "green",
        "blue",
        "purple",
        "pink",
    }
)
View = Literal["published", "draft"]
BLOCK_TYPES = {
    "paragraph",
    "heading",
    "bulletListItem",
    "numberedListItem",
    "checkListItem",
    "quote",
    "codeBlock",
    "image",
    "video",
    "table",
    "divider",
}
_TEXT_LAYOUT_TYPES = frozenset(
    {"paragraph", "heading", "bulletListItem", "numberedListItem", "checkListItem"}
)
_SHARED_PROPERTY_TYPES = {
    "textColor": _TEXT_LAYOUT_TYPES | {"quote", "table"},
    "backgroundColor": _TEXT_LAYOUT_TYPES | {"quote", *MEDIA_ROUTES},
    "textAlignment": _TEXT_LAYOUT_TYPES | set(MEDIA_ROUTES),
}


def validate_slug(value: str) -> str:
    """Keep application routes unavailable to all document slug admission paths."""
    if value in RESERVED_SLUGS:
        raise ValueError("this slug is reserved for documentation creation")
    return value


DocSlug = Annotated[
    str,
    Field(min_length=1, max_length=100, pattern=SLUG),
    AfterValidator(validate_slug),
]


class Input(BaseModel):
    """Reject unknown fields rather than silently dropping editorial intent."""

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def valid_database_text(cls, value: Any) -> Any:
        """Reject invalid PostgreSQL text, including nested snapshot strings."""
        pending = [value]
        while pending:
            item = pending.pop()
            if isinstance(item, str):
                if "\x00" in item:
                    raise ValueError("text contains invalid Unicode")
                try:
                    item.encode("utf-8")
                except UnicodeEncodeError as exc:
                    raise ValueError("text contains invalid Unicode") from exc
            elif isinstance(item, dict):
                pending.extend(item.keys())
                pending.extend(item.values())
            elif isinstance(item, (list, tuple)):
                pending.extend(item)
        return value


def safe_link(value: str) -> bool:
    """Allow navigable web, mail, and application-relative links without script
    schemes."""
    return (
        bool(value)
        and not any(ord(c) < 32 or c == "\\" for c in value)
        and (
            value.startswith("/")
            and not value.startswith("//")
            or value.startswith("#")
            or urlsplit(value).scheme in {"https", "http", "mailto"}
        )
    )


def inline_text(content: Any) -> str:
    """Read only supported BlockNote text and link spans, validating their styles."""
    if not isinstance(content, list):
        raise ValueError("block content must be an inline array")
    text = []
    for item in content:
        if not isinstance(item, dict):
            raise ValueError("invalid inline content")
        if item.get("type") == "text" and set(item) <= {"type", "text", "styles"}:
            if not isinstance(item.get("text"), str) or not isinstance(
                item.get("styles", {}), dict
            ):
                raise ValueError("invalid text span")
            for key, value in item.get("styles", {}).items():
                if key in {
                    "bold",
                    "italic",
                    "underline",
                    "strike",
                    "code",
                } and isinstance(value, bool):
                    continue
                if (
                    key in {"textColor", "backgroundColor"}
                    and isinstance(value, str)
                    and value in COLORS
                ):
                    continue
                raise ValueError("unsupported text style")
            text.append(item["text"])
        elif (
            item.get("type") == "link"
            and set(item) <= {"type", "href", "content"}
            and isinstance(item.get("href"), str)
            and safe_link(item["href"])
        ):
            link_content = item.get("content")
            if not isinstance(link_content, list):
                raise ValueError("link content must be an inline array")
            if any(
                span.get("type") != "text"
                for span in link_content
                if isinstance(span, dict)
            ):
                raise ValueError("links may contain text only")
            text.append(inline_text(link_content))
        else:
            raise ValueError("unsupported inline content")
    return "".join(text)


def _table_columns(rows: list[dict[str, Any]]) -> int:
    """Count grid columns, including merged cells and earlier rowspans."""
    occupied: list[int] = []
    columns = 0
    for row_index, row in enumerate(rows):
        column = 0
        for cell in row["cells"]:
            while column < len(occupied) and occupied[column] > 0:
                column += 1
            props = {} if isinstance(cell, list) else cell.get("props", {})
            end = column + props.get("colspan", 1)
            if row_index and end > columns:
                raise ValueError("table rows must have the same width")
            occupied.extend([0] * max(0, end - len(occupied)))
            if any(occupied[slot] for slot in range(column, end)):
                raise ValueError("table cells cannot overlap")
            for slot in range(column, end):
                occupied[slot] = max(occupied[slot], props.get("rowspan", 1))
            columns = max(columns, end)
            column = end
        if not occupied or any(remaining == 0 for remaining in occupied):
            raise ValueError("table rows must cover the entire width")
        occupied = [max(0, remaining - 1) for remaining in occupied]
    if any(occupied):
        raise ValueError("table rowspans cannot extend beyond the final row")
    return columns


def table_text(content: Any) -> str:
    """Validate bounded BlockNote tables and collect their cell text for search."""
    if (
        not isinstance(content, dict)
        or content.get("type") != "tableContent"
        or set(content) - {"type", "rows", "columnWidths", "headerRows", "headerCols"}
    ):
        raise ValueError("invalid table content")
    rows = content.get("rows")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 200:
        raise ValueError("tables require 1 to 200 rows")
    widths = content.get("columnWidths", [])
    if (
        not isinstance(widths, list)
        or len(widths) > 20
        or any(
            w is not None and (type(w) not in {int, float} or not 0 < w <= 4096)
            for w in widths
        )
    ):
        raise ValueError("invalid table column widths")
    for name in ("headerRows", "headerCols"):
        if name in content and (
            type(content[name]) is not int or not 0 <= content[name] <= 200
        ):
            raise ValueError("invalid table headers")
    text = []
    for row in rows:
        if (
            not isinstance(row, dict)
            or set(row) != {"cells"}
            or not isinstance(row["cells"], list)
            or len(row["cells"]) > 20
        ):
            raise ValueError("invalid table row")
        for cell in row["cells"]:
            if isinstance(cell, list):
                text.append(inline_text(cell))
                continue
            if (
                not isinstance(cell, dict)
                or cell.get("type") != "tableCell"
                or set(cell) - {"type", "content", "props"}
            ):
                raise ValueError("invalid table cell")
            props = cell.get("props", {})
            if not isinstance(props, dict):
                raise ValueError("invalid cell properties")
            for key, value in props.items():
                if (
                    key in {"colspan", "rowspan"}
                    and type(value) is int
                    and 1 <= value <= 20
                ):
                    continue
                if (
                    key in {"textColor", "backgroundColor"}
                    and isinstance(value, str)
                    and value in COLORS
                ):
                    continue
                if (
                    key == "textAlignment"
                    and isinstance(value, str)
                    and value in {"left", "center", "right", "justify"}
                ):
                    continue
                raise ValueError("unsupported cell property")
            text.append(inline_text(cell.get("content", [])))
    columns = _table_columns(rows)
    if len(widths) > columns:
        raise ValueError("table column widths exceed its dimensions")
    if (
        content.get("headerRows", 0) > len(rows)
        or content.get("headerCols", 0) > columns
    ):
        raise ValueError("table headers exceed its dimensions")
    return "\n".join(text)


def walk_blocks(blocks: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """Visit each validated block and its descendants in document order."""
    for block in blocks:
        yield block
        yield from walk_blocks(block.get("children", []))


def block_map(blocks: list[dict[str, Any]]) -> dict[str, str]:
    """Flatten validated blocks to stable identities and plain text."""
    result = {}
    for block in walk_blocks(blocks):
        result[block["id"]] = (
            table_text(block.get("content"))
            if block["type"] == "table"
            else inline_text(block.get("content", []))
            if block["type"] not in MEDIA_ROUTES
            else block.get("props", {}).get("caption", "")
        )
    return result


def media_digest(block: dict[str, Any]) -> str | None:
    """The CAS digest a media block's url names, or None when it is not media or its
    url is not its own type's upload route."""
    route = MEDIA_ROUTES.get(block.get("type", ""))
    url = block.get("props", {}).get("url")
    match = MEDIA_PATH.fullmatch(url) if route and isinstance(url, str) else None
    return match.group(2) if match and match.group(1) == route else None


def validate_blocks(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Admit a bounded BlockNote subset with unique IDs and private media references."""
    seen: set[str] = set()

    def walk(items: list[dict[str, Any]], depth: int) -> None:
        """Validate each block and its bounded nested children."""
        if depth > 8 or not isinstance(items, list):
            raise ValueError("invalid block nesting")
        for block in items:
            if not isinstance(block, dict) or set(block) - {
                "id",
                "type",
                "props",
                "content",
                "children",
            }:
                raise ValueError("unsupported block fields")
            key = block.get("id")
            if (
                not isinstance(key, str)
                or not re.fullmatch(r"[\w-]{1,100}", key)
                or key in seen
            ):
                raise ValueError("block IDs must be unique identifiers")
            seen.add(key)
            if (
                len(seen) > 1000
                or not isinstance(block.get("type"), str)
                or block["type"] not in BLOCK_TYPES
            ):
                raise ValueError("unsupported block type or too many blocks")
            props = block.get("props", {})
            if not isinstance(props, dict):
                raise ValueError("invalid block properties")
            for name, value in props.items():
                if (
                    name in {"textColor", "backgroundColor"}
                    and block["type"] in _SHARED_PROPERTY_TYPES[name]
                    and isinstance(value, str)
                    and value in COLORS
                ):
                    continue
                if (
                    name == "textAlignment"
                    and block["type"] in _SHARED_PROPERTY_TYPES[name]
                    and isinstance(value, str)
                    and value in {"left", "center", "right", "justify"}
                ):
                    continue
                if (
                    name == "level"
                    and block["type"] == "heading"
                    and type(value) is int
                    and value in {1, 2, 3}
                ):
                    continue
                if (
                    name == "start"
                    and block["type"] == "numberedListItem"
                    and type(value) is int
                    and 1 <= value <= 100_000
                ):
                    continue
                if (
                    name == "checked"
                    and block["type"] == "checkListItem"
                    and isinstance(value, bool)
                ):
                    continue
                if (
                    name == "language"
                    and block["type"] == "codeBlock"
                    and isinstance(value, str)
                    and len(value) <= 40
                ):
                    continue
                if block["type"] in MEDIA_ROUTES:
                    if name == "url" and media_digest(block) is not None:
                        continue
                    if (
                        name in {"caption", "name"}
                        and isinstance(value, str)
                        and len(value) <= 1000
                    ):
                        continue
                    if name in {"showPreview"} and isinstance(value, bool):
                        continue
                    if (
                        name in {"previewWidth"}
                        and type(value) in {int, float}
                        and 0 < value <= 4096
                    ):
                        continue
                raise ValueError("unsupported block property")
            if block["type"] == "table":
                table_text(block.get("content"))
            elif block["type"] in {*MEDIA_ROUTES, "divider"}:
                if block.get("content", []) != []:
                    raise ValueError("non-text blocks cannot contain inline text")
            else:
                inline_text(block.get("content", []))
            if block["type"] in MEDIA_ROUTES and media_digest(block) is None:
                raise ValueError(
                    f"{block['type']}s must use uploaded documentation assets"
                )
            walk(block.get("children", []), depth + 1)

    walk(blocks, 0)
    if len(json.dumps(blocks, ensure_ascii=False).encode("utf-8")) > 256_000:
        raise ValueError("document exceeds 256 KB")
    return blocks


class Target(Input):
    """A stable contextual help key bound to a concrete block."""

    key: str = Field(min_length=1, max_length=150, pattern=r"^[a-zA-Z0-9_.-]+$")
    block_id: str | None = Field(default=None, min_length=1, max_length=100)


class PageIn(Input):
    """A full document snapshot; navigation metadata changes with its content."""

    slug: DocSlug
    title: str = Field(min_length=1, max_length=200)
    parent_id: UUID | None = None
    position: int = Field(default=0, ge=0, le=100_000)
    blocks: list[dict[str, Any]] = Field(default_factory=list)
    targets: list[Target] = Field(default_factory=list, max_length=100)
    source_refs: list[str] = Field(default_factory=list, max_length=100)

    @field_validator("blocks")
    @classmethod
    def valid_blocks(cls, value: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Validate the editor's structured content before any database write."""
        return validate_blocks(value)

    @model_validator(mode="after")
    def valid_references(self) -> PageIn:
        """Reject dangling targets, duplicate keys, and excessive source references."""
        ids = {block["id"] for block in walk_blocks(self.blocks)}
        if len({t.key for t in self.targets}) != len(self.targets) or any(
            t.block_id is not None and t.block_id not in ids for t in self.targets
        ):
            raise ValueError("targets need unique keys and existing block IDs")
        if any(len(ref) > 1000 for ref in self.source_refs) or not self.title.strip():
            raise ValueError("invalid title or source reference")
        return self


class Expected(Input):
    """The draft a mutation was based on, required for optimistic concurrency."""

    expected_revision_id: UUID


class SeedUpdate(Input):
    """Whether updating guides from the repository also publishes them."""

    publish: bool = False


class PageEdit(PageIn):
    """A complete replacement snapshot guarded by the previous draft revision."""

    expected_revision_id: UUID


class RestoreIn(Expected):
    """A historical revision to copy into a new draft revision."""

    revision_id: UUID


class DocsCommentIn(Input):
    """A page thread, block anchor, or reply pinned to exactly one revision."""

    revision_id: UUID
    block_id: str | None = Field(default=None, min_length=1, max_length=100)
    quote: str | None = Field(default=None, min_length=1, max_length=10_000)
    start: int | None = Field(default=None, ge=0, le=MAX_COMMENT_OFFSET)
    end: int | None = Field(default=None, ge=0, le=MAX_COMMENT_OFFSET)
    body: str = Field(min_length=1, max_length=10_000)
    parent_id: UUID | None = None

    @field_validator("body")
    @classmethod
    def nonblank_body(cls, value: str) -> str:
        """Reject an empty discussion without changing the author's text."""
        if not value.strip():
            raise ValueError("comment body cannot be empty")
        return value

    @model_validator(mode="after")
    def ordered_offsets(self) -> DocsCommentIn:
        """Require both offsets and a nonempty forward selection."""
        if (
            (self.quote is None) != (self.start is None)
            or (self.start is None) != (self.end is None)
            or (
                self.start is not None
                and self.end is not None
                and self.end <= self.start
            )
        ):
            raise ValueError("selection offsets must form an ordered range")
        if self.quote is not None and self.block_id is None:
            raise ValueError("a selection requires a block")
        if self.parent_id is not None and any(
            value is not None
            for value in (self.block_id, self.quote, self.start, self.end)
        ):
            raise ValueError("replies inherit their parent anchor")
        return self


class DocsResolveIn(Input):
    """Explicitly set a root thread's resolution."""

    resolved: bool


class ProposalIn(Input):
    """Suggest replacement, insertion, or a new page without changing any document."""

    page_id: UUID | None = None
    base_revision_id: UUID | None = None
    kind: Literal["replace", "insert", "new_page"]
    target_block_id: str | None = Field(default=None, min_length=1, max_length=100)
    blocks: list[dict[str, Any]] = Field(min_length=1)
    title: str | None = Field(default=None, min_length=1, max_length=200)
    slug: DocSlug | None = None
    parent_id: UUID | None = None
    position: int = Field(default=0, ge=0, le=100_000)

    @field_validator("blocks")
    @classmethod
    def valid_blocks(cls, value: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Validate proposal blocks with the same contract as document content."""
        return validate_blocks(value)

    @model_validator(mode="after")
    def valid_kind(self) -> ProposalIn:
        """Require exactly the metadata each proposal kind can apply."""
        if self.kind == "new_page":
            if (
                self.page_id
                or self.base_revision_id
                or self.target_block_id is not None
                or not self.slug
                or not self.title
                or not self.title.strip()
            ):
                raise ValueError(
                    "new page proposals require title and slug without a base page"
                )
        elif (
            not self.page_id
            or not self.base_revision_id
            or not self.target_block_id
            or self.title
            or self.slug
            or self.parent_id
            or self.position != 0
        ):
            raise ValueError("block proposals require page, revision and target only")
        return self


class RejectIn(Input):
    """Require a concise explanation when rejecting an editorial proposal."""

    reason: str = Field(min_length=1, max_length=2000)

    @field_validator("reason")
    @classmethod
    def nonblank_reason(cls, value: str) -> str:
        """Require an explanation without changing the submitted text."""
        if not value.strip():
            raise ValueError("a rejection needs an explanation")
        return value


class AcceptIn(Input):
    """A block proposal requires the current draft; new-page proposals have no base."""

    expected_revision_id: UUID | None = None


CommentIn = DocsCommentIn
ResolveIn = DocsResolveIn
