"""Fakes for unit tests of the custom benchmark services: a session that answers each
read from a queue and keeps each write, the rows those services read, and the notice."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Iterable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.tables import CustomBenchmark, Task
from ge_api.services import canonical_task_counts, live_changes
from ge_core.models.common import DIGEST_PATTERN
from ge_core.ports.identity import Principal, Role
from ge_core.task_taxonomy import BENCHMARK_TAXONOMY_REGISTRY, TaxonomyAxis

OWNER = Principal(user_id="owner-1", role=Role.CONTRIBUTOR)
ADMIN = Principal(user_id="admin-1", role=Role.ADMIN)
DOMAINS = [
    term.key for term in BENCHMARK_TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.DOMAIN)
]
CAPABILITY = BENCHMARK_TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.CAPABILITY)[0].key
PUBLISHED_AT = datetime(2026, 10, 1, tzinfo=UTC)
EARLIER = datetime(2026, 11, 1, tzinfo=UTC)
LATER = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture
def notices(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """The live notice a member write sends readers of the comparison definition."""
    notice = AsyncMock()
    monkeypatch.setattr(live_changes, "notify_comparison_definition", notice)
    return notice


@pytest.fixture
def member_locks(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The member-row lock entry points, recorded: their reads would take the answers
    a test queued for the write after them (`test_member_lock_order.py` covers them)."""
    locks = SimpleNamespace(
        benchmark=AsyncMock(return_value=[]), task=AsyncMock(return_value=[])
    )
    monkeypatch.setattr(canonical_task_counts, "lock_benchmark_writes", locks.benchmark)
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", locks.task)
    return locks


class Scalars(list[Any]):
    """One `scalars` answer, iterated or read whole with `.all()`."""

    def all(self) -> list[Any]:
        """Every value."""
        return list(self)


class Result:
    """One `execute` answer: the rows its statement returned, read the ways the
    services read them."""

    def __init__(self, rows: Iterable[Any] = (), *, rowcount: int = 0) -> None:
        """Hold *rows* in the order the statement returned them."""
        self.rows = list(rows)
        self.rowcount = rowcount

    def __iter__(self) -> Iterator[Any]:
        """The rows, as a `for` over the result reads them."""
        return iter(self.rows)

    def mappings(self) -> Result:
        """The same rows, which a test queues as dicts when the code reads by column."""
        return self

    def tuples(self) -> Result:
        """The same rows, which a test queues as tuples when the code unpacks them."""
        return self

    def all(self) -> list[Any]:
        """Every row."""
        return list(self.rows)

    def one(self) -> Any:
        """The only row, from a statement that always finds exactly one."""
        (row,) = self.rows
        return row

    def scalar_one(self) -> Any:
        """The only row's only value, as a read of the database clock takes it."""
        ((value,),) = self.rows
        return value

    def one_or_none(self) -> Any:
        """The one row, or None when the statement found nothing."""
        return self.rows[0] if self.rows else None

    def first(self) -> Any:
        """The first row, or None."""
        return self.rows[0] if self.rows else None


class Session:
    """A session whose reads answer from queues, in the order the code reads, and whose
    writes are kept for the test to read."""

    def __init__(
        self,
        *,
        executes: Iterable[Result | Iterable[Any]] = (),
        scalar: Iterable[Any] = (),
        scalars: Iterable[Iterable[Any]] = (),
        gets: dict[tuple[type, Any], Any] | None = None,
        flush_error: Exception | None = None,
    ) -> None:
        """Queue each read's answer; *flush_error* is raised by the first flush."""
        self.executes = [
            answer if isinstance(answer, Result) else Result(answer)
            for answer in executes
        ]
        self.scalar_values = list(scalar)
        self.scalar_batches = [list(batch) for batch in scalars]
        self.gets = gets or {}
        self.flush_error = flush_error
        self.added: list[Any] = []
        self.refreshed: list[Any] = []
        self.expunged: list[Any] = []
        self.identity_map: dict[Any, Any] = {}

    # Review findings shown invalid: answers ignore the statement, as a test may use no
    # database (Tests 5) and assert no SQL text (STA-264), so a filter that is only SQL
    # runs unpinned; reads go uncounted, since a count pins the plan, not what a reader
    # sees. A write with no RETURNING needs no answer: an empty queue returns no rows.
    async def execute(self, _statement: object, *_args: object) -> Result:
        """The next queued answer; a write with none queued returns no rows."""
        return self.executes.pop(0) if self.executes else Result()

    async def scalar(self, _statement: object, _values: object = None) -> Any:
        """The next queued value, None once none is left."""
        return self.scalar_values.pop(0) if self.scalar_values else None

    async def scalars(self, _statement: object, _values: object = None) -> Scalars:
        """The next queued batch; a read the test did not expect raises IndexError."""
        return Scalars(self.scalar_batches.pop(0))

    async def get(self, model: type, key: object) -> Any:
        """The stored row of *model* under *key*, or None when there is none."""
        return self.gets.get((model, key))

    async def get_one(self, model: type, key: object) -> Any:
        """The stored row of *model* under *key*, which must be there."""
        return self.gets[(model, key)]

    @asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        """A savepoint: what raises inside it propagates."""
        yield

    async def flush(self) -> None:
        """Raise the queued flush error once, else give each unset UUID key that has a
        column default the id its insert would give; one with no default stays unset."""
        error, self.flush_error = self.flush_error, None
        if error is not None:
            raise error
        for row in self.added:
            mapper = sa.inspect(row).mapper
            for column in mapper.primary_key:
                name = mapper.get_property_by_column(column).key
                defaulted = (
                    column.default is not None or column.server_default is not None
                )
                if (
                    defaulted
                    and isinstance(column.type, sa.Uuid)
                    and getattr(row, name) is None
                ):
                    setattr(row, name, uuid4())

    def add(self, row: Any) -> None:
        """Keep a row the code made."""
        self.added.append(row)

    def add_all(self, rows: Iterable[Any]) -> None:
        """Keep each row the code made, in order."""
        self.added.extend(rows)

    async def refresh(self, row: Any) -> None:
        """Record a refresh of *row*."""
        self.refreshed.append(row)

    def expunge(self, row: Any) -> None:
        """Record *row* and take it out of the identity map, as a real expunge does."""
        self.expunged.append(row)
        self.identity_map = {
            key: kept for key, kept in self.identity_map.items() if kept is not row
        }


def task(name: str, *, org: str = "acme", **columns: Any) -> Task:
    """A task version as its row holds it. A digest the tasks table's `digest_check`
    would refuse raises ValueError, since the fake session never stores the row."""
    refused = sorted(
        column
        for column, value in columns.items()
        if column.endswith("digest")
        and value is not None
        and not re.fullmatch(DIGEST_PATTERN, value)
    )
    if refused:
        raise ValueError(f"{name}: {refused} would fail the tasks table's digest_check")
    values: dict[str, Any] = {
        "task_id": uuid4(),
        "org": org,
        "name": name,
        "version": 1,
        "digest": f"sha256:{sha256(uuid4().bytes).hexdigest()}",
        "contributor_id": OWNER.user_id,
        "forked_from_digest": None,
        "title": name.title(),
    }
    return Task(**(values | columns))


def benchmark(**columns: Any) -> CustomBenchmark:
    """A live benchmark the owner holds, stamped with the current taxonomy; a public one
    carries the publication time its table's `published_when_public` check needs."""
    values: dict[str, Any] = {
        "benchmark_id": uuid4(),
        "owner_id": OWNER.user_id,
        "name": "Ledger tasks",
        "description": "Reconciling books",
        "visibility": "private",
        "published_at": None,
        "domain_keys": [DOMAINS[0]],
        "capability_keys": [CAPABILITY],
        "environment_keys": [],
        "tags": [],
        "taxonomy_version": BENCHMARK_TAXONOMY_REGISTRY.version,
        "archived_at": None,
        "deletion_started_at": None,
    } | columns
    if values["visibility"] == "public" and values["published_at"] is None:
        values["published_at"] = PUBLISHED_AT
    return CustomBenchmark(**values)
