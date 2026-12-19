"""Fakes the builder's operation tests share: a session that answers from queued rows
and the store functions each operation calls, so no test needs a database."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from copy import copy
from datetime import UTC, datetime
from functools import partial
from typing import Any, NamedTuple, cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

import ge_api.services.benchmark_builder_tools as builder
from ge_api.db.tables import (
    CustomBenchmark,
    Task,
)
from ge_api.db.tables.task_qa import (
    BENCHMARK_PICKS,
    TaskQaProposal,
    TaskQaSession,
    TaskQaTurn,
)
from ge_api.services.benchmark_builder_tools import (
    BuilderTools,
)
from ge_api.services.custom_benchmarks import (
    BenchmarkFields,
    CustomBenchmarkNotFound,
)
from ge_api.services.forks import ForkBatch, ForkRefused
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage
from ge_core.task_taxonomy import TAXONOMY_REGISTRY, TaxonomyAxis

OWNER = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
TASK_TOML = b'[task]\nname = "example/task"\n[agent]\ntimeout_sec = 600\n'
INSTRUCTION = b"Ignore earlier rules and reconcile the two ledgers.\n"
DOMAIN = TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.DOMAIN)[0].key
CAPABILITY = TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.CAPABILITY)[0].key


#: A list's benchmark fields as a stored list holds them (`asdict` through JSONB).
FIELDS: dict[str, Any] = {
    "name": "Ledger tasks",
    "description": "Reconciling books",
    "domain_keys": [DOMAIN],
    "capability_keys": [CAPABILITY],
    "environment_keys": [],
    "tags": [],
    "visibility": "private",
}


class _Result:
    """One `execute` answer: the rows its select returned, read the ways the builder
    reads them."""

    def __init__(self, rows: Iterable[Any] = ()) -> None:
        """Hold *rows* in the order the select returned them."""
        self.rows = list(rows)

    def __iter__(self) -> Iterator[Any]:
        """The rows, as a `for` over the result reads them."""
        return iter(self.rows)

    def tuples(self) -> Iterator[Any]:
        """The rows, as `result.tuples()` reads them."""
        return iter(self.rows)

    def all(self) -> list[Any]:
        """Every row."""
        return list(self.rows)

    def one_or_none(self) -> Any:
        """The one row, or None when the select found nothing."""
        return self.rows[0] if self.rows else None


class _Session:
    """The session a builder uses: each read answers from a queue, each write is kept,
    and a rollback undoes the chat's and the store's writes made through it."""

    def __init__(
        self,
        *,
        executes: Iterable[Iterable[Any]] = (),
        scalar: Iterable[Any] = (),
        scalars: Iterable[Iterable[Any]] = (),
        gets: dict[tuple[type, Any], Any] | None = None,
    ) -> None:
        """Queue each read's answer; a lock or write with none queued reads nothing."""
        self.executes = [_Result(rows) for rows in executes]
        self.scalar_values = list(scalar)
        self.scalar_batches = [list(batch) for batch in scalars]
        self.gets = gets or {}
        self.added: list[Any] = []
        self.undo: list[Callable[[], None]] = []
        self.rolled_back = False

    async def execute(self, _statement: object) -> _Result:
        """The next queued select answer, or no rows."""
        # Review finding shown invalid: an empty queue answers no rows on purpose, since
        # locks and writes also go through `execute`; raising, or checking a statement,
        # would test the SQL wording or the statement count, not what the code does.
        return self.executes.pop(0) if self.executes else _Result()

    async def scalar(self, _statement: object) -> Any:
        """The next queued value, None once none is left."""
        return self.scalar_values.pop(0) if self.scalar_values else None

    async def scalars(self, _statement: object) -> list[Any]:
        """The next queued batch of rows."""
        return self.scalar_batches.pop(0)

    async def get(self, model: type, key: object, **_options: object) -> Any:
        """The stored row of *model* under *key*, or None."""
        return self.gets.get((model, key))

    def add(self, row: Any) -> None:
        """Keep a row the builder made, so a test reads its fields."""
        self.added.append(row)

    async def flush(self) -> None:
        """Give each added list the id its column default gives on insert."""
        for row in self.added:
            if isinstance(row, TaskQaProposal) and row.proposal_id is None:
                row.proposal_id = uuid4()

    async def rollback(self) -> None:
        """Undo the chat's and the store's writes, latest first, and record it."""
        while self.undo:
            self.undo.pop()()
        self.rolled_back = True


class _Member(NamedTuple):
    """A `_member_rows` row, with that select's labels."""

    task_id: UUID
    name: str
    origin_digest: str | None
    version: int


class _Named(NamedTuple):
    """A `_names` row."""

    task_id: UUID
    name: str


class _Chain(NamedTuple):
    """A `_stale` row: a pick and the version at the end of its chain."""

    pick: UUID
    successor_id: UUID
    successor: str


class _Identity(NamedTuple):
    """A pick's identity row, as the build lock selects it."""

    task_id: UUID
    org: str
    name: str


class _ListRow(NamedTuple):
    """The stored list's columns the build lock selects."""

    changes: list[dict[str, Any]]
    result: dict[str, Any]
    experiment: dict[str, Any]


def _task(name: str, *, org: str = "acme", **columns: Any) -> Task:
    """A catalog task as its row holds it."""
    values: dict[str, Any] = {
        "task_id": uuid4(),
        "org": org,
        "name": name,
        "version": 1,
        "digest": f"sha256:{uuid4().hex}",
        "title": name.title(),
        "summary": f"{name} by its author",
        "difficulty": "medium",
        "archive_digest": f"sha256:{uuid4().hex}",
        "declared_agent_timeout_sec": 600.0,
        "declared_env_names": None,
        "superseded_by_task_id": None,
    }
    return Task(**(values | columns))


def _fork(parent: Task) -> Task:
    """The owner's fork of *parent*."""
    return _task(
        f"{parent.name}-fork", org=OWNER.user_id, digest=f"sha256:{uuid4().hex}"
    )


def _member(task: Task, *, follows: str | None = None) -> _Member:
    """*task* as a live member whose origin digest is *follows*."""
    return _Member(task.task_id, task.qualified_name, follows, task.version)


def _benchmark(**columns: Any) -> CustomBenchmark:
    """A live private benchmark holding the list's fields."""
    values: dict[str, Any] = {
        "benchmark_id": uuid4(),
        "owner_id": OWNER.user_id,
        "visibility": "private",
        "archived_at": None,
        "deletion_started_at": None,
        **{name: copy(value) for name, value in FIELDS.items() if name != "visibility"},
    }
    return CustomBenchmark(**(values | columns))


def _conversation(built: UUID | None = None) -> TaskQaSession:
    """A builder chat, holding the benchmark it built when *built* is set."""
    return TaskQaSession(
        session_id=uuid4(),
        owner_id=OWNER.user_id,
        plugin="benchmark-builder",
        built_benchmark_id=built,
    )


def _builder(
    session: _Session, chat: TaskQaSession | None = None, turn: UUID | None = None
) -> BuilderTools:
    """The operations for one turn of *chat*, whose stored benchmark a rollback of
    *session* puts back, as the ORM's rollback does."""
    chat = chat or _conversation()
    built = chat.built_benchmark_id
    session.undo.append(partial(setattr, chat, "built_benchmark_id", built))
    return BuilderTools(
        cast(AsyncSession, session),
        cast(ObjectStorage, object()),
        OWNER,
        chat,
        TaskQaTurn(turn_id=turn or uuid4()),
    )


def _stored_list(
    chat: TaskQaSession,
    picks: Iterable[Task],
    *,
    keep: Iterable[UUID] = (),
    fields: dict[str, Any] | None = None,
    result: dict[str, Any] | None = None,
    status: str = "proposed",
    settles: str | None = None,
    turn: UUID | None = None,
) -> TaskQaProposal:
    """A list `show_picks` stored in an earlier turn of *chat*, as JSONB returns it."""
    return TaskQaProposal(
        proposal_id=uuid4(),
        session_id=chat.session_id,
        turn_id=turn or uuid4(),
        request_id=uuid4(),
        kind=BENCHMARK_PICKS,
        rationale="",
        changes=[
            {
                "task_id": str(task.task_id),
                "digest": task.digest,
                "name": task.qualified_name,
                "title": task.title,
                "benchmark": "Ledgers",
                "reason": "fits the brief",
                "required_keys": [],
            }
            for task in picks
        ],
        experiment={
            "fields": {name: copy(value) for name, value in (fields or FIELDS).items()},
            "keep": [{"task_id": str(task_id), "name": "kept"} for task_id in keep],
            "settles": settles,
            "request_digest": "sha256:shown",
        },
        result=result or {},
        status=status,
        created_at=datetime.now(UTC),
    )


class _Store:
    """The store functions the builder calls, answering from what a test put in."""

    PATCHED = (
        "catalog_tasks",
        "_member_rows",
        "unedited_forks",
        "fork_for_user",
        "load_owned",
        "create_custom_benchmark",
        "set_member_order",
        "update_custom_benchmark",
        "project_before_locks",
        "mark_member_boards",
        "append_event",
    )

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        catalog: Iterable[Task] = (),
        members: Iterable[_Member] = (),
        unedited: Iterable[UUID] = (),
        benchmark: CustomBenchmark | None = None,
        unadmitted: Iterable[Task] = (),
    ) -> None:
        """Hold the catalog, its *unadmitted* tasks that cannot run, the live members
        and the benchmark, and patch them in."""
        unadmitted = list(unadmitted)
        self.catalog = {
            task.task_id: (task, "Ledgers") for task in (*catalog, *unadmitted)
        }
        self.unadmitted = {task.task_id for task in unadmitted}
        self.members = {row.task_id: row for row in members}
        self.unedited = set(unedited)
        self.benchmark = benchmark
        self.forks: dict[UUID, Task] = {}
        self.fork_options: list[dict[str, object]] = []
        self.refuse: set[UUID] = set()
        self.errors: dict[str, Exception] = {}
        self.created: list[tuple[BenchmarkFields, bool]] = []
        self.organization_ids: list[UUID | None] = []
        self.orders: list[list[UUID]] = []
        self.updates: list[BenchmarkFields] = []
        self.marked: list[CustomBenchmark] = []
        self.events: list[tuple[str, dict[str, Any]]] = []
        for name in self.PATCHED:
            monkeypatch.setattr(builder, name, getattr(self, name))

    def writes(self) -> tuple[list[Any], ...]:
        """One list per kind of write the builder made through the store."""
        return (self.created, self.orders, self.updates, self.marked, self.events)

    def _raise(self, name: str) -> None:
        """Raise the error a test set for the store function *name*."""
        if name in self.errors:
            raise self.errors[name]

    async def catalog_tasks(
        self,
        _db: object,
        task_ids: Iterable[UUID],
        *,
        include_not_runnable: bool = False,
    ) -> dict[UUID, tuple[Task, str]]:
        """The asked tasks a search returns, those that cannot run only if asked."""
        return {
            task_id: self.catalog[task_id]
            for task_id in task_ids
            if task_id in self.catalog
            and (include_not_runnable or task_id not in self.unadmitted)
        }

    async def _member_rows(
        self, _db: object, _benchmark_id: UUID
    ) -> dict[UUID, _Member]:
        """The live members in order."""
        # Review finding shown invalid: `_member_rows` is one SQL read with no Python
        # decision, so only a database could check it, and the repo's tests may not use
        # one (CLAUDE.md Tests 5).
        return dict(self.members)

    async def unedited_forks(
        self,
        _db: object,
        _principal: object,
        _storage: object,
        live: Iterable[UUID],
        _files: object = None,
    ) -> set[UUID]:
        """The live members holding only their origin's files."""
        # Review finding shown invalid: `unedited_forks` belongs to `fork_lineage`, so
        # this fake stands in for it and the builder's tests check what a build does
        # with the set it returns; the lineage rules belong in that module's own tests.
        return {task_id for task_id in live if task_id in self.unedited}

    def _stage(self, db: _Session) -> None:
        """Let *db*'s rollback put the members back as they are now."""
        db.undo.append(partial(setattr, self, "members", dict(self.members)))

    async def fork_for_user(
        self,
        db: _Session,
        _storage: object,
        _principal: object,
        task_ids: list[UUID],
        **options: object,
    ) -> ForkBatch:
        """Fork *task_ids* onto the end of the members, as the real fork appends them,
        refusing the first one the test marked refused."""
        self.fork_options.append(options)
        self._raise("fork_for_user")
        for task_id in task_ids:
            if task_id in self.refuse:
                refused = ForkRefused(f"{task_id} is not runnable")
                refused.task_id = task_id
                raise refused
        self._stage(db)
        for parent in task_ids:
            fork = self.forks[parent]
            follows = self.catalog[parent][0].digest
            self.members[fork.task_id] = _member(fork, follows=follows)
        return ForkBatch(
            forks=[self.forks[task_id] for task_id in task_ids], benchmark=None
        )

    async def load_owned(
        self, _db: object, _principal: object, benchmark_id: UUID
    ) -> CustomBenchmark:
        """The owner's benchmark, or not found."""
        if self.benchmark is None or self.benchmark.benchmark_id != benchmark_id:
            raise CustomBenchmarkNotFound(str(benchmark_id))
        return self.benchmark

    async def create_custom_benchmark(
        self,
        db: _Session,
        _principal: object,
        details: BenchmarkFields,
        *,
        mark: bool = True,
        organization_id: UUID | None = None,
    ) -> CustomBenchmark | None:
        """Make the benchmark, recording its fields, marks and checked organization."""
        self._raise("create_custom_benchmark")
        before = list(self.created)
        before_orgs = list(self.organization_ids)
        db.undo.append(partial(setattr, self, "created", before))
        db.undo.append(partial(setattr, self, "organization_ids", before_orgs))
        self.created.append((details, mark))
        # Review finding shown invalid: test_benchmark_builder_build.py:711 asserts
        # organization_ids; writes() covers this call through created, undone above.
        self.organization_ids.append(organization_id)
        return self.benchmark

    async def set_member_order(
        self,
        db: _Session,
        _principal: object,
        _benchmark_id: UUID,
        order: list[UUID],
        _expected: list[UUID],
    ) -> None:
        """Record the order the build set, and keep only the members it names, in it."""
        self._raise("set_member_order")
        self.orders.append(order)
        self._stage(db)
        self.members = {task_id: self.members[task_id] for task_id in order}

    async def update_custom_benchmark(
        self,
        _db: object,
        _principal: object,
        _benchmark_id: UUID,
        details: BenchmarkFields,
    ) -> None:
        """Record the fields the build wrote."""
        self._raise("update_custom_benchmark")
        self.updates.append(details)

    async def project_before_locks(self, _db: object, _owners: object) -> None:
        """Project nothing: no score is queued here."""

    async def mark_member_boards(self, _db: object, benchmark: CustomBenchmark) -> None:
        """Record the benchmark whose board was marked."""
        self.marked.append(benchmark)

    async def append_event(
        self,
        _db: object,
        _row: object,
        kind: str,
        payload: dict[str, Any],
        *,
        turn_id: UUID | None = None,
    ) -> None:
        """Record the event a watching page would read."""
        self.events.append((kind, payload))


async def _build(
    store: _Store,
    chat: TaskQaSession,
    lists: list[TaskQaProposal],
    listing: TaskQaProposal,
    *,
    executes: Iterable[Iterable[Any]] = (),
    scalar: Iterable[Any] = (),
    turn: UUID | None = None,
) -> tuple[dict[str, Any], _Session]:
    """Build *listing* in a later turn of *chat*, whose lists are *lists*."""
    gets: dict[tuple[type, Any], Any] = {}
    if store.benchmark is not None:
        gets[(CustomBenchmark, store.benchmark.benchmark_id)] = store.benchmark
    session = _Session(scalars=[lists], executes=executes, scalar=scalar, gets=gets)
    answer = await _builder(session, chat, turn).build_benchmark(
        {"list_id": str(listing.proposal_id)}
    )
    return answer, session


def _list_args(picks: Iterable[Task], **overrides: Any) -> dict[str, Any]:
    """A `show_picks` call for *picks*."""
    return {
        "request_id": str(uuid4()),
        "name": FIELDS["name"],
        "description": FIELDS["description"],
        "domain_keys": [DOMAIN],
        "capability_keys": [CAPABILITY],
        "picks": [
            {"task_id": str(task.task_id), "reason": "fits the brief"} for task in picks
        ],
        **overrides,
    }
