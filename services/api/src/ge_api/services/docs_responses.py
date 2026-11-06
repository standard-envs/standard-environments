"""Typed wire shapes for documentation pages and their revision history."""

from datetime import datetime
from typing import Any, NotRequired
from uuid import UUID

from typing_extensions import TypedDict

from ge_api.services.docs_content import Target


class PageSummary(TypedDict):
    """The audience-selected navigation metadata for one page."""

    id: UUID
    slug: str
    title: str
    parent_id: UUID | None
    position: int
    revision_id: UUID
    published_revision_id: UUID | None
    targets: list[Target]
    updated_at: datetime
    excerpt: NotRequired[str]


class PageSnapshot(PageSummary):
    """The selected complete snapshot, with private references only in draft view."""

    blocks: list[dict[str, Any]]
    source_refs: NotRequired[list[str]]


class PageCollection(TypedDict):
    """A bounded page or search-result window."""

    items: list[PageSummary]
    total: int
    limit: int
    offset: int


class HistoryRevision(TypedDict):
    """An immutable, operator-visible historical snapshot."""

    id: UUID
    page_id: UUID
    slug: str
    title: str
    parent_id: UUID | None
    position: int
    blocks: list[dict[str, Any]]
    targets: list[Target]
    source_refs: list[str]
    created_by: str
    created_at: datetime


class HistoryCollection(TypedDict):
    """A bounded window of immutable revisions."""

    items: list[HistoryRevision]
    total: int
    limit: int
    offset: int
