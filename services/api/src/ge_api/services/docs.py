"""Validated documents, transactional revision changes, and revision-bound
collaboration."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, load_only

from ge_api.db.tables.docs import (
    DocComment,
    DocImage,
    DocPage,
    DocProposal,
    DocPublication,
    DocRevision,
)
from ge_core.ports.identity import Principal

IMAGE_PATH = re.compile(r"^/api/ge/docs/images/([a-f0-9]{64})$")
SLUG = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
RESERVED_SLUGS = frozenset({"new"})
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
    "table",
    "divider",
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


def safe_link(value: str) -> bool:
    """Allow navigable web, mail, and application-relative links without script
    schemes."""
    return (
        bool(value)
        and not any(ord(c) < 32 for c in value)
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
                    and value
                    in {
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
            if any(
                span.get("type") != "text"
                for span in item.get("content", [])
                if isinstance(span, dict)
            ):
                raise ValueError("links may contain text only")
            text.append(inline_text(item.get("content")))
        else:
            raise ValueError("unsupported inline content")
    return "".join(text)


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
            or not 1 <= len(row["cells"]) <= 20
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
                    and value
                    in {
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
    return "\n".join(text)


def block_map(blocks: list[dict[str, Any]]) -> dict[str, str]:
    """Flatten validated blocks to stable identities and plain text."""
    result = {}
    for block in blocks:
        result[block["id"]] = (
            table_text(block.get("content"))
            if block["type"] == "table"
            else inline_text(block.get("content", []))
            if block["type"] != "image"
            else block.get("props", {}).get("caption", "")
        )
        result.update(block_map(block.get("children", [])))
    return result


def validate_blocks(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Admit a bounded BlockNote subset with unique IDs and private image references."""
    if len(json.dumps(blocks).encode()) > 256_000:
        raise ValueError("document exceeds 256 KB")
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
            if len(seen) > 1000 or block.get("type") not in BLOCK_TYPES:
                raise ValueError("unsupported block type or too many blocks")
            props = block.get("props", {})
            if not isinstance(props, dict):
                raise ValueError("invalid block properties")
            for name, value in props.items():
                if (
                    name in {"textColor", "backgroundColor"}
                    and isinstance(value, str)
                    and value
                    in {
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
                ):
                    continue
                if (
                    name == "textAlignment"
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
                    name == "isToggleable"
                    and block["type"] == "heading"
                    and isinstance(value, bool)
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
                if block["type"] == "image":
                    if (
                        name == "url"
                        and isinstance(value, str)
                        and IMAGE_PATH.fullmatch(value)
                    ):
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
            else:
                inline_text(block.get("content", []))
            if block["type"] == "image" and not IMAGE_PATH.fullmatch(
                str(props.get("url", ""))
            ):
                raise ValueError("images must use uploaded documentation assets")
            walk(block.get("children", []), depth + 1)

    walk(blocks, 0)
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
        ids = block_map(self.blocks)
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


class PageEdit(PageIn):
    """A complete replacement snapshot guarded by the previous draft revision."""

    expected_revision_id: UUID


class RestoreIn(Expected):
    """A historical revision to copy into a new draft revision."""

    revision_id: UUID


class CommentIn(Input):
    """A page thread, block anchor, or reply pinned to exactly one revision."""

    revision_id: UUID
    block_id: str | None = Field(default=None, max_length=100)
    quote: str | None = Field(default=None, max_length=10_000)
    start: int | None = Field(default=None, ge=0)
    end: int | None = Field(default=None, ge=0)
    body: str = Field(min_length=1, max_length=10_000)
    parent_id: UUID | None = None


class ResolveIn(Input):
    """Explicitly set a root thread's resolution."""

    resolved: bool


class ProposalIn(Input):
    """Suggest replacement, insertion, or a new page without changing any document."""

    page_id: UUID | None = None
    base_revision_id: UUID | None = None
    kind: Literal["replace", "insert", "new_page"]
    target_block_id: str | None = Field(default=None, max_length=100)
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
                or self.target_block_id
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
        ):
            raise ValueError("block proposals require page, revision and target only")
        return self


class RejectIn(Input):
    """Require a concise explanation when rejecting an editorial proposal."""

    reason: str = Field(min_length=1, max_length=2000)


class AcceptIn(Input):
    """A block proposal requires the current draft; new-page proposals have no base."""

    expected_revision_id: UUID | None = None


def operator(principal: Principal) -> None:
    """Require the existing Admin and Dev operator boundary."""
    if not principal.is_admin:
        raise HTTPException(403, "documentation drafts require an admin or dev")


def check_view(principal: Principal, view: View) -> None:
    """Keep private draft metadata and content behind the operator boundary."""
    if view == "draft":
        operator(principal)


async def write_lock(session: AsyncSession) -> None:
    """Serialize the small documentation write domain, including hierarchy changes."""
    await session.execute(sa.text("SELECT pg_advisory_xact_lock(hashtext('ge.docs'))"))


async def page_revision(
    session: AsyncSession, page_id: UUID, view: View
) -> tuple[DocPage, DocRevision]:
    """Resolve a page's selected immutable revision, never falling back to its draft."""
    pointer = DocPage.revision_id if view == "draft" else DocPage.published_revision_id
    row = (
        await session.execute(
            sa.select(DocPage, DocRevision)
            .join(DocRevision, DocRevision.id == pointer)
            .where(DocPage.id == page_id)
        )
    ).first()
    if row is None:
        raise HTTPException(404, "documentation page not found")
    return row[0], row[1]


def page_out(
    page: DocPage, revision: DocRevision, view: View, include_content: bool = True
) -> dict[str, Any]:
    """Render only the chosen revision and hide unpublished identifiers from readers."""
    data = {
        "id": page.id,
        "slug": revision.slug,
        "title": revision.title,
        "parent_id": revision.parent_id,
        "position": revision.position,
        "revision_id": revision.id,
        "published_revision_id": page.published_revision_id,
        "targets": json.loads(revision.targets),
        "updated_at": revision.created_at,
    }
    if include_content:
        data["blocks"] = json.loads(revision.blocks)
        if view == "draft":
            data["source_refs"] = json.loads(revision.source_refs)
    return data


def envelope(items: list[Any], total: int, limit: int, offset: int) -> dict[str, Any]:
    """Use the same bounded list response for every documentation collection."""
    return {"items": items, "total": total, "limit": limit, "offset": offset}


async def pages(
    session: AsyncSession,
    principal: Principal,
    view: View,
    limit: int,
    offset: int,
    query: str | None = None,
) -> dict[str, Any]:
    """Read a stable page window; search filters only the selected audience's
    revision."""
    check_view(principal, view)
    pointer = DocPage.revision_id if view == "draft" else DocPage.published_revision_id
    statement = sa.select(DocPage, DocRevision).join(
        DocRevision, DocRevision.id == pointer
    )
    if query is not None:
        statement = statement.where(
            DocRevision.search_text.icontains(query, autoescape=True)
        )
    total = (
        await session.scalar(
            sa.select(sa.func.count()).select_from(statement.subquery())
        )
        or 0
    )
    statement = statement.options(
        load_only(
            DocRevision.id,
            DocRevision.page_id,
            DocRevision.slug,
            DocRevision.title,
            DocRevision.parent_id,
            DocRevision.position,
            DocRevision.targets,
            DocRevision.created_at,
        )
    )
    if query is not None:
        statement = statement.add_columns(sa.func.left(DocRevision.search_text, 300))
    rows = await session.execute(
        statement.order_by(DocRevision.position, DocRevision.slug, DocPage.id)
        .limit(limit)
        .offset(offset)
    )
    items = [
        page_out(row[0], row[1], view, include_content=False)
        | ({"excerpt": row[2]} if query is not None else {})
        for row in rows
    ]
    return envelope(items, total, limit, offset)


async def read_page(
    session: AsyncSession, principal: Principal, slug: str, view: View
) -> dict[str, Any]:
    """Look up a slug against the selected snapshot, including published rename
    history."""
    check_view(principal, view)
    pointer = DocPage.revision_id if view == "draft" else DocPage.published_revision_id
    row = (
        await session.execute(
            sa.select(DocPage, DocRevision)
            .join(DocRevision, DocRevision.id == pointer)
            .where(DocRevision.slug == slug)
        )
    ).first()
    if row is None and view == "published":
        previous = aliased(DocRevision)
        row = (
            await session.execute(
                sa.select(DocPage, DocRevision)
                .join(DocRevision, DocRevision.id == pointer)
                .join(previous, previous.page_id == DocPage.id)
                .join(DocPublication, DocPublication.revision_id == previous.id)
                .where(previous.slug == slug)
                .limit(1)
            )
        ).first()
    if row is None:
        raise HTTPException(404, "documentation page not found")
    return page_out(row[0], row[1], view)


async def validate_snapshot(
    session: AsyncSession, page_id: UUID, body: PageIn, view: View = "draft"
) -> None:
    """Check slug uniqueness, global contextual targets, parent existence, and
    cycles."""
    pointer = DocPage.revision_id if view == "draft" else DocPage.published_revision_id
    rows = list(
        await session.scalars(
            sa.select(DocRevision)
            .options(
                load_only(
                    DocRevision.id,
                    DocRevision.page_id,
                    DocRevision.slug,
                    DocRevision.parent_id,
                    DocRevision.targets,
                )
            )
            .join(DocPage, pointer == DocRevision.id)
            .where(DocPage.id != page_id)
        )
    )
    historical_owner = await session.scalar(
        sa.select(DocRevision.id)
        .join(DocPublication, DocPublication.revision_id == DocRevision.id)
        .where(DocRevision.page_id != page_id, DocRevision.slug == body.slug)
        .limit(1)
    )
    if historical_owner is not None or any(r.slug == body.slug for r in rows):
        raise HTTPException(409, "this documentation slug is already in use")
    target_keys = {t.key for t in body.targets}
    if any(target_keys & {t["key"] for t in json.loads(r.targets)} for r in rows):
        raise HTTPException(
            409, "a contextual help key already belongs to another page"
        )
    parents = {r.page_id: r.parent_id for r in rows}
    cursor = body.parent_id
    seen = {page_id}
    while cursor is not None:
        if cursor in seen:
            raise HTTPException(409, "documentation hierarchy cannot contain a cycle")
        if cursor not in parents:
            raise HTTPException(409, f"parent page must have a {view} revision")
        seen.add(cursor)
        cursor = parents[cursor]
    await validate_images(session, body.blocks)


async def validate_images(session: AsyncSession, blocks: list[dict[str, Any]]) -> None:
    """Require uploaded metadata for every validated document image reference."""
    digests = {
        block["props"]["url"].rsplit("/", 1)[-1]
        for block in walk_blocks(blocks)
        if block["type"] == "image"
    }
    if digests:
        uploaded = set(
            await session.scalars(
                sa.select(DocImage.sha256).where(DocImage.sha256.in_(digests))
            )
        )
        if digests - uploaded:
            raise HTTPException(422, "image has not been uploaded")


def walk_blocks(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flatten nested editor blocks while retaining the original objects."""
    return [
        item
        for block in blocks
        for item in [block, *walk_blocks(block.get("children", []))]
    ]


async def append_revision(
    session: AsyncSession, page: DocPage, body: PageIn, principal: Principal
) -> DocRevision:
    """Append a complete immutable revision and advance only its draft pointer."""
    await validate_snapshot(session, page.id, body)
    revision = DocRevision(
        page_id=page.id,
        slug=body.slug,
        title=body.title.strip(),
        parent_id=body.parent_id,
        position=body.position,
        blocks=json.dumps(body.blocks),
        targets=json.dumps([t.model_dump() for t in body.targets]),
        source_refs=json.dumps(body.source_refs),
        search_text=body.title + "\n" + "\n".join(block_map(body.blocks).values()),
        created_by=principal.user_id,
    )
    session.add(revision)
    await session.flush()
    page.revision_id = revision.id
    page.updated_at = datetime.now(UTC)
    await session.flush()
    return revision


def expect(page: DocPage, expected: UUID) -> None:
    """Refuse overwriting a draft advanced since this editor loaded it."""
    if page.revision_id != expected:
        raise HTTPException(409, "the draft changed; reload before applying this edit")


async def create_page(
    session: AsyncSession, principal: Principal, body: PageIn
) -> dict[str, Any]:
    """Create a private draft page without publishing it."""
    operator(principal)
    await write_lock(session)
    page = DocPage()
    session.add(page)
    await session.flush()
    revision = await append_revision(session, page, body, principal)
    await session.commit()
    return page_out(page, revision, "draft")


async def edit_page(
    session: AsyncSession, principal: Principal, page_id: UUID, body: PageEdit
) -> dict[str, Any]:
    """Advance a draft atomically only when its expected revision still matches."""
    operator(principal)
    await write_lock(session)
    page, _ = await page_revision(session, page_id, "draft")
    expect(page, body.expected_revision_id)
    revision = await append_revision(
        session,
        page,
        PageIn.model_validate(body.model_dump(exclude={"expected_revision_id"})),
        principal,
    )
    await session.commit()
    return page_out(page, revision, "draft")


async def publish_page(
    session: AsyncSession, principal: Principal, page_id: UUID, body: Expected
) -> dict[str, Any]:
    """Publish exactly the expected draft after checking the public hierarchy."""
    operator(principal)
    await write_lock(session)
    page, revision = await page_revision(session, page_id, "draft")
    expect(page, body.expected_revision_id)
    snapshot = PageIn(
        slug=revision.slug,
        title=revision.title,
        parent_id=revision.parent_id,
        position=revision.position,
        blocks=json.loads(revision.blocks),
        targets=json.loads(revision.targets),
        source_refs=json.loads(revision.source_refs),
    )
    await validate_snapshot(session, page.id, snapshot, "published")
    page.published_revision_id = revision.id
    if await session.get(DocPublication, revision.id) is None:
        session.add(
            DocPublication(revision_id=revision.id, created_by=principal.user_id)
        )
    await session.commit()
    return page_out(page, revision, "draft")


async def history(
    session: AsyncSession, principal: Principal, page_id: UUID, limit: int, offset: int
) -> dict[str, Any]:
    """Read bounded private revision history with content and source references."""
    operator(principal)
    await page_revision(session, page_id, "draft")
    condition = DocRevision.page_id == page_id
    total = (
        await session.scalar(
            sa.select(sa.func.count()).select_from(DocRevision).where(condition)
        )
        or 0
    )
    rows = await session.scalars(
        sa.select(DocRevision)
        .where(condition)
        .order_by(DocRevision.created_at.desc(), DocRevision.id)
        .limit(limit)
        .offset(offset)
    )
    items = [
        {
            "id": r.id,
            "page_id": r.page_id,
            "slug": r.slug,
            "title": r.title,
            "parent_id": r.parent_id,
            "position": r.position,
            "blocks": json.loads(r.blocks),
            "targets": json.loads(r.targets),
            "source_refs": json.loads(r.source_refs),
            "created_by": r.created_by,
            "created_at": r.created_at,
        }
        for r in rows
    ]
    return envelope(items, total, limit, offset)


async def restore(
    session: AsyncSession, principal: Principal, page_id: UUID, body: RestoreIn
) -> dict[str, Any]:
    """Copy a historical snapshot into a fresh draft revision without publishing."""
    operator(principal)
    revision = await session.get(DocRevision, body.revision_id)
    if revision is None or revision.page_id != page_id:
        raise HTTPException(404, "documentation revision not found")
    edit = PageEdit(
        expected_revision_id=body.expected_revision_id,
        slug=revision.slug,
        title=revision.title,
        parent_id=revision.parent_id,
        position=revision.position,
        blocks=json.loads(revision.blocks),
        targets=json.loads(revision.targets),
        source_refs=json.loads(revision.source_refs),
    )
    return await edit_page(session, principal, page_id, edit)


def normalized(text: str | None) -> str:
    """Compare complete block text conservatively while ignoring whitespace changes."""
    return " ".join((text or "").split())


def comment_out(comment: DocComment, current: DocRevision) -> dict[str, Any]:
    """Keep changed or removed anchors explicitly attached to their earlier text."""
    blocks = block_map(json.loads(current.blocks))
    same = (
        comment.block_id is None
        or comment.block_id in blocks
        and normalized(blocks[comment.block_id]) == normalized(comment.original_text)
    )
    return {
        "id": comment.id,
        "page_id": comment.page_id,
        "revision_id": comment.revision_id,
        "block_id": comment.block_id,
        "quote": comment.quote,
        "start": comment.start,
        "end": comment.end,
        "original_text": comment.original_text,
        "body": comment.body,
        "parent_id": comment.parent_id,
        "resolved": comment.resolved,
        "public": comment.public,
        "author_id": comment.author_id,
        "author_name": comment.author_name,
        "created_at": comment.created_at,
        "anchor_status": "current" if same else "earlier",
    }


async def comments(
    session: AsyncSession,
    principal: Principal,
    page_id: UUID | None,
    resolved: bool | None,
    limit: int,
    offset: int,
    view: View = "published",
) -> dict[str, Any]:
    """Read page discussions or an operator queue without exposing draft threads."""
    check_view(principal, view)
    if page_id is None:
        operator(principal)
    else:
        await page_revision(session, page_id, view)
    pointer = DocPage.revision_id if view == "draft" else DocPage.published_revision_id
    statement = (
        sa.select(DocComment, DocRevision)
        .join(DocPage, DocPage.id == DocComment.page_id)
        .join(DocRevision, DocRevision.id == pointer)
    )
    if page_id is not None:
        statement = statement.where(DocComment.page_id == page_id)
    if resolved is not None:
        statement = statement.where(DocComment.resolved == resolved)
    if view == "published":
        statement = statement.where(
            DocComment.public.is_(True),
            sa.exists().where(DocPublication.revision_id == DocComment.revision_id),
        )
    total = (
        await session.scalar(
            sa.select(sa.func.count()).select_from(statement.subquery())
        )
        or 0
    )
    rows = await session.execute(
        statement.order_by(DocComment.created_at, DocComment.id)
        .limit(limit)
        .offset(offset)
    )
    return envelope([comment_out(c, r) for c, r in rows], total, limit, offset)


async def revision_for_collaboration(
    session: AsyncSession, principal: Principal, page_id: UUID, revision_id: UUID
) -> tuple[DocPage, DocRevision]:
    """Allow contributions to the current published revision or an operator's draft."""
    page, current = await page_revision(
        session, page_id, "draft" if principal.is_admin else "published"
    )
    if revision_id not in {current.id, page.published_revision_id}:
        raise HTTPException(
            409, "the documentation changed; reload before contributing"
        )
    revision = await session.get(DocRevision, revision_id)
    if revision is None or revision.page_id != page.id:
        raise HTTPException(404, "documentation revision not found")
    return page, revision


async def add_comment(
    session: AsyncSession, principal: Principal, page_id: UUID, body: CommentIn
) -> dict[str, Any]:
    """Create a thread or a reply with validated revision and original-text anchors."""
    await write_lock(session)
    if body.parent_id:
        await page_revision(
            session, page_id, "draft" if principal.is_admin else "published"
        )
        parent = await session.get(DocComment, body.parent_id)
        if parent is None or parent.page_id != page_id or parent.parent_id is not None:
            raise HTTPException(422, "reply must belong to a root thread on this page")
        if not principal.is_admin and not parent.public:
            raise HTTPException(404, "documentation thread not found")
        revision = await session.get(DocRevision, parent.revision_id)
        if revision is None:
            raise HTTPException(404, "documentation revision not found")
    else:
        page, revision = await revision_for_collaboration(
            session, principal, page_id, body.revision_id
        )
    values = body.model_dump()
    if not body.body.strip():
        raise HTTPException(422, "comment body cannot be empty")
    if body.parent_id:
        # The first lookup retains parent, so the identity map serves this get without
        # another SELECT, as test_reply_parent_lookup_uses_identity_map measures.
        parent = await session.get(DocComment, body.parent_id)
        if parent is None or parent.page_id != page_id or parent.parent_id is not None:
            raise HTTPException(
                422, "replies must belong to a root thread on this page"
            )
        if parent.revision_id != body.revision_id:
            raise HTTPException(409, "reply must retain its thread's original revision")
        public = parent.public
        values.update(
            resolved=parent.resolved,
            block_id=parent.block_id,
            quote=parent.quote,
            start=parent.start,
            end=parent.end,
        )
    else:
        public = revision.id == page.published_revision_id
    original = block_map(json.loads(revision.blocks)).get(values["block_id"])
    if values["block_id"] is not None and original is None:
        raise HTTPException(422, "comment block is not in this revision")
    start, end, quote = values["start"], values["end"], values["quote"]
    if (
        (start is None) != (end is None)
        or start is not None
        and (
            original is None
            or end <= start
            or end > len(original)
            or quote != original[start:end]
        )
    ):
        raise HTTPException(422, "selection offsets must exactly match the quoted text")
    if quote and (original is None or quote not in original):
        raise HTTPException(422, "selected text must belong to the anchored block")
    comment = DocComment(
        **values,
        public=public,
        page_id=page_id,
        original_text=original,
        author_id=principal.user_id,
        author_name=principal.display_name,
    )
    comment.body = comment.body.strip()
    session.add(comment)
    await session.commit()
    return comment_out(comment, revision)


async def resolve_comment(
    session: AsyncSession, principal: Principal, comment_id: UUID, body: ResolveIn
) -> dict[str, Any]:
    """Operators resolve or reopen a complete thread, including its replies."""
    operator(principal)
    await write_lock(session)
    comment = await session.get(DocComment, comment_id)
    if comment is None or comment.parent_id is not None:
        raise HTTPException(404, "documentation thread not found")
    await session.execute(
        sa.update(DocComment)
        .where(sa.or_(DocComment.id == comment.id, DocComment.parent_id == comment.id))
        .values(resolved=body.resolved)
    )
    _, revision = await page_revision(session, comment.page_id, "draft")
    await session.commit()
    return comment_out(comment, revision)


def proposal_out(proposal: DocProposal) -> dict[str, Any]:
    """Render a proposal without private source references or accepted draft content."""
    return {
        "id": proposal.id,
        "page_id": proposal.page_id,
        "base_revision_id": proposal.base_revision_id,
        "kind": proposal.kind,
        "target_block_id": proposal.target_block_id,
        "blocks": json.loads(proposal.blocks),
        "title": proposal.title,
        "slug": proposal.slug,
        "parent_id": proposal.parent_id,
        "position": proposal.position,
        "status": proposal.status,
        "author_id": proposal.author_id,
        "author_name": proposal.author_name,
        "created_at": proposal.created_at,
        "accepted_revision_id": proposal.accepted_revision_id,
        "decision_note": proposal.decision_note,
    }


async def proposals(
    session: AsyncSession,
    principal: Principal,
    page_id: UUID | None,
    status: str | None,
    limit: int,
    offset: int,
) -> dict[str, Any]:
    """List vetted users' public suggestions and include private proposals for
    operators."""
    statement = sa.select(DocProposal)
    if page_id is not None:
        await page_revision(
            session, page_id, "draft" if principal.is_admin else "published"
        )
        statement = statement.where(DocProposal.page_id == page_id)
    if status is not None:
        statement = statement.where(DocProposal.status == status)
    if not principal.is_admin:
        statement = statement.where(DocProposal.public.is_(True))
    total = (
        await session.scalar(
            sa.select(sa.func.count()).select_from(statement.subquery())
        )
        or 0
    )
    rows = await session.scalars(
        statement.order_by(DocProposal.created_at.desc(), DocProposal.id)
        .limit(limit)
        .offset(offset)
    )
    items = [proposal_out(row) for row in rows]
    if not principal.is_admin:
        for item in items:
            item["accepted_revision_id"] = None
    return envelope(items, total, limit, offset)


async def add_proposal(
    session: AsyncSession, principal: Principal, body: ProposalIn
) -> dict[str, Any]:
    """Store a suggestion with its base, without editing or publishing any page."""
    await write_lock(session)
    if body.page_id and body.base_revision_id:
        _, revision = await revision_for_collaboration(
            session, principal, body.page_id, body.base_revision_id
        )
        base_blocks = json.loads(revision.blocks)
        if body.target_block_id is None or body.target_block_id not in block_map(
            base_blocks
        ):
            raise HTTPException(422, "proposal target is not in the base revision")
        try:
            block_proposal_snapshot(
                revision, body.target_block_id, body.blocks, body.kind
            )
        except ValueError as exc:
            raise HTTPException(
                422,
                "proposal conflicts with base blocks or contextual targets",
            ) from exc
    if body.parent_id:
        await page_revision(
            session, body.parent_id, "draft" if principal.is_admin else "published"
        )
    await validate_images(session, body.blocks)
    values = body.model_dump(exclude={"blocks"})
    public = (
        not principal.is_admin
        or body.base_revision_id is not None
        and await session.get(DocPublication, body.base_revision_id) is not None
    )
    if body.kind == "new_page" and principal.is_admin:
        parent = await session.get(DocPage, body.parent_id) if body.parent_id else None
        public = parent is None or parent.published_revision_id is not None
    row = DocProposal(
        **values,
        public=public,
        blocks=json.dumps(body.blocks),
        author_id=principal.user_id,
        author_name=principal.display_name,
    )
    session.add(row)
    await session.commit()
    return proposal_out(row)


def apply_blocks(
    blocks: list[dict[str, Any]],
    target: str,
    replacement: list[dict[str, Any]],
    kind: str,
) -> list[dict[str, Any]]:
    """Apply one already validated insertion or replacement at the target's nesting
    level."""
    result = []
    for block in blocks:
        if block["id"] == target:
            applied = (
                replacement
                if kind == "insert"
                else [replacement[0] | {"id": target}, *replacement[1:]]
            )
            result.extend(([block] if kind == "insert" else []) + applied)
        else:
            result.append(
                block
                | {
                    "children": apply_blocks(
                        block.get("children", []), target, replacement, kind
                    )
                }
            )
    return result


def block_proposal_snapshot(
    revision: DocRevision,
    target: str,
    replacement: list[dict[str, Any]],
    kind: str,
) -> PageIn:
    """Apply a suggestion and validate the complete snapshot and its retained links."""
    return PageIn(
        slug=revision.slug,
        title=revision.title,
        parent_id=revision.parent_id,
        position=revision.position,
        blocks=apply_blocks(json.loads(revision.blocks), target, replacement, kind),
        targets=json.loads(revision.targets),
        source_refs=json.loads(revision.source_refs),
    )


async def accept_proposal(
    session: AsyncSession, principal: Principal, proposal_id: UUID, body: AcceptIn
) -> dict[str, Any]:
    """Accept once into a private draft, refusing stale bases and duplicate block
    IDs."""
    operator(principal)
    await write_lock(session)
    proposal = await session.get(DocProposal, proposal_id)
    if proposal is None:
        raise HTTPException(404, "documentation proposal not found")
    if proposal.status != "pending":
        raise HTTPException(409, "this proposal has already been handled")
    if proposal.kind == "new_page":
        assert proposal.slug is not None and proposal.title is not None
        if body.expected_revision_id is not None:
            raise HTTPException(422, "new page proposals have no draft base")
        page = DocPage()
        session.add(page)
        await session.flush()
        snapshot = PageIn(
            slug=proposal.slug,
            title=proposal.title,
            parent_id=proposal.parent_id,
            position=proposal.position,
            blocks=json.loads(proposal.blocks),
        )
    else:
        assert proposal.page_id is not None and proposal.target_block_id is not None
        page, previous = await page_revision(session, proposal.page_id, "draft")
        if body.expected_revision_id is None:
            raise HTTPException(422, "expected_revision_id is required")
        expect(page, body.expected_revision_id)
        if proposal.base_revision_id != page.revision_id:
            raise HTTPException(
                409, "proposal is based on earlier text; submit a new proposal"
            )
        try:
            snapshot = block_proposal_snapshot(
                previous,
                proposal.target_block_id,
                json.loads(proposal.blocks),
                proposal.kind,
            )
        except ValueError as exc:
            raise HTTPException(
                409, "proposal conflicts with current block IDs or contextual targets"
            ) from exc
    revision = await append_revision(session, page, snapshot, principal)
    proposal.status = "accepted"
    proposal.accepted_revision_id = revision.id
    await session.commit()
    return page_out(page, revision, "draft")


async def reject_proposal(
    session: AsyncSession, principal: Principal, proposal_id: UUID, body: RejectIn
) -> dict[str, Any]:
    """Reject a pending suggestion without changing document content."""
    operator(principal)
    await write_lock(session)
    proposal = await session.get(DocProposal, proposal_id)
    if proposal is None:
        raise HTTPException(404, "documentation proposal not found")
    if proposal.status != "pending":
        raise HTTPException(409, "this proposal has already been handled")
    if not body.reason.strip():
        raise HTTPException(422, "a rejection needs an explanation")
    proposal.status = "rejected"
    proposal.decision_note = body.reason.strip()
    await session.commit()
    return proposal_out(proposal)
