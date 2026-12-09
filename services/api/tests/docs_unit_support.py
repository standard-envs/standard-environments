"""Lightweight structural stand-ins for documentation service unit tests."""

import json
from collections.abc import Iterable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import Result, Scalars, Session
from selected_reads_support import selected_rows

from ge_api.db.tables.docs import DocPage, DocRevision

PAGE = UUID("00000000-0000-0000-0000-000000000001")
REVISION = UUID("00000000-0000-0000-0000-000000000003")


def namespace(**fields: Any) -> Any:
    """Provide stored fields without constructing a database row."""
    return SimpleNamespace(**fields)


def has_predicate(statement: Any, predicate: Any) -> bool:
    """Find an enforced WHERE predicate without rendering SQL text."""
    from sqlalchemy.sql import operators
    from sqlalchemy.sql.elements import BooleanClauseList, Grouping
    from sqlalchemy.sql.selectable import Subquery

    def conjunct_has(clause: Any) -> bool:
        """Match direct predicates and descend through positive conjunctions."""
        if clause.compare(predicate):
            return True
        if isinstance(clause, Grouping):
            return conjunct_has(clause.element)
        return (
            isinstance(clause, BooleanClauseList)
            and clause.operator is operators.and_
            and any(conjunct_has(child) for child in clause.clauses)
        )

    if statement.whereclause is not None and conjunct_has(statement.whereclause):
        return True
    sources = statement.get_final_froms()
    return (
        len(sources) == 1
        and isinstance(sources[0], Subquery)
        and has_predicate(sources[0].element, predicate)
    )


class DocsSession(Session):
    """A session that answers each read from its stored rows and the rows it flushed,
    and the media cursor from queued pages."""

    def __init__(
        self,
        *stored: Any,
        fetches: Iterable[list[str]] = (),
        fetch_error: Exception | None = None,
        close_error: Exception | None = None,
    ) -> None:
        """Hold *stored* rows, and what each cursor FETCH and CLOSE does."""
        super().__init__()
        self.stored = list(stored)
        self.fetches = list(fetches)
        self.fetch_error = fetch_error
        self.close_error = close_error
        self.executed: list[Any] = []
        self.events: list[str] = []
        self.parameters: dict[str, Any] = {}
        self.commits = 0

    async def execute(self, statement: Any, parameters: Any = None) -> Any:
        """The rows the statement selects, or the cursor's answer to its text."""
        self.executed.append(statement)
        if isinstance(statement, sa.TextClause):
            return self.cursor(statement.text, parameters)
        self.events.append("execute")
        return Result(selected_rows(statement, self.stored))

    async def scalars(self, statement: Any) -> Scalars:
        """The first value of each row the statement selects."""
        return Scalars(row[0] for row in await self.execute(statement))

    async def scalar(self, statement: Any) -> Any:
        """The first value the statement selects, or None."""
        return next(iter(await self.scalars(statement)), None)

    async def get(self, model: type, key: object) -> Any:
        """The stored row of *model* under *key*, or None."""
        self.events.append(f"get:{model.__name__}")
        identity = sa.inspect(model).primary_key_from_instance
        rows = (row for row in self.stored if type(row) is model)
        return next((row for row in rows if identity(row) == (key,)), None)

    async def get_one(self, model: type, key: object) -> Any:
        """The stored row of *model* under *key*, which must be there."""
        found = await self.get(model, key)
        assert found is not None
        return found

    def add(self, row: Any) -> None:
        """Keep a row the code made, unread until it is flushed."""
        self.events.append(f"add:{type(row).__name__}")
        super().add(row)

    async def flush(self) -> None:
        """Key the added rows and let the reads that follow find them."""
        self.events.append("flush")
        await super().flush()
        self.stored.extend(row for row in self.added if row not in self.stored)

    async def commit(self) -> None:
        """Flush and count the commit."""
        await self.flush()
        self.commits += 1

    def cursor(self, sql: str, parameters: dict[str, Any] | None) -> Any:
        """Record a DECLARE's binds, and answer a FETCH with the next page queued."""
        if sql.startswith("DECLARE"):
            self.parameters = parameters or {}
        if sql.startswith("CLOSE") and self.close_error is not None:
            raise self.close_error
        if not sql.startswith("FETCH"):
            return Result()
        if self.fetch_error is not None:
            raise self.fetch_error
        page = Scalars(self.fetches.pop(0) if self.fetches else [])
        return SimpleNamespace(scalars=lambda: page)


def recording_lock(monkeypatch: pytest.MonkeyPatch, module: Any) -> AsyncMock:
    """Replace a service's write lock with one that records where it was taken."""

    async def take_lock(session: DocsSession) -> None:
        """Record that the caller serialized the documentation write domain."""
        session.events.append("lock")

    mock = AsyncMock(side_effect=take_lock)
    monkeypatch.setattr(module, "write_lock", mock)
    return mock


def stored_page(
    page_id: UUID = PAGE, *, revision: Any = None, published: Any = None
) -> DocPage:
    """A page row pointing at its draft and published revisions."""
    return DocPage(
        id=page_id,
        revision_id=None if revision is None else revision.id,
        published_revision_id=None if published is None else published.id,
    )


def stored_revision(
    revision_id: UUID = REVISION,
    *,
    targets: tuple[str, ...] = (),
    blocks: list[dict[str, object]] | None = None,
    source_refs: tuple[str, ...] = (),
    **columns: Any,
) -> DocRevision:
    """A stored revision carrying the snapshot fields the services read."""
    values: dict[str, Any] = {
        "page_id": PAGE,
        "slug": "guide",
        "title": "Guide",
        "parent_id": None,
        "position": 0,
        "search_text": "Guide",
        "created_by": "u-1",
        "created_at": datetime(2026, 1, 1, tzinfo=UTC),
    }
    return DocRevision(
        id=revision_id,
        blocks=json.dumps([text_block()] if blocks is None else blocks),
        targets=json.dumps([{"key": key, "block_id": None} for key in targets]),
        source_refs=json.dumps(source_refs),
        **(values | columns),
    )


def image_block(digest: str, name: str = "img") -> dict[str, object]:
    """A BlockNote image block naming the uploaded asset of its own route."""
    return {
        "id": name,
        "type": "image",
        "props": {"url": f"/api/ge/docs/images/{digest}"},
        "content": [],
    }


def text_block(block_id: str = "a", text: str = "hello") -> dict[str, object]:
    """A paragraph block whose text the search index and anchors read."""
    return {
        "id": block_id,
        "type": "paragraph",
        "props": {},
        "content": [{"type": "text", "text": text, "styles": {}}],
        "children": [],
    }
