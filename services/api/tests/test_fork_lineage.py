"""DB-free unit tests for bidirectional fork lineage and unedited fork checks."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from row_shape_support import DIGEST, is_stored_digest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ClauseElement

from ge_api.db.tables import Task, TaskDraft
from ge_api.services import fork_lineage
from ge_api.services.authoring import AuthoringNotFound
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage


def _compile_sql_with_params(statement: ClauseElement) -> tuple[str, dict[str, Any]]:
    """Render *statement* with PostgreSQL dialect alongside its bound params."""
    compiled = statement.compile(dialect=postgresql.dialect())
    return " ".join(str(compiled).split()), dict(compiled.params)


def _assert_contributor_parent_lookup(
    statement: ClauseElement, *, expected_task_id: UUID, expected_user_id: str
) -> None:
    """Verify parent lookup fails closed on both task_id and contributor_id."""
    sql, params = _compile_sql_with_params(statement)
    where_clause = sql.split(" WHERE ", 1)[1]
    assert " OR " not in where_clause
    assert "true" not in where_clause.lower()
    clauses = where_clause.split(" AND ")
    assert len(clauses) == 2
    assert clauses[0].startswith("tasks.task_id = ")
    assert clauses[1].startswith("tasks.contributor_id = ")
    assert expected_task_id in params.values()
    assert expected_user_id in params.values()


class _FakeScalarsResult:
    """Result wrapper exposing `.all()` over queued ORM rows."""

    def __init__(self, items: list[Any]) -> None:
        """Store queued rows returned by `.all()`."""
        self._items = items

    def all(self) -> list[Any]:
        """Return all queued ORM rows."""
        return list(self._items)


class _FakeExecuteResult:
    """Result wrapper exposing `.all()` over queued aggregate tuples."""

    def __init__(self, rows: list[tuple[UUID, int, int, int, int]]) -> None:
        """Store queued SQL aggregate tuples."""
        self._rows = rows

    def all(self) -> list[tuple[UUID, int, int, int, int]]:
        """Return queued aggregate tuples."""
        return list(self._rows)


class _FakeSession:
    """In-memory AsyncSession double for fork lineage SQL reads."""

    def __init__(
        self,
        *,
        parent: Task | None = None,
        scalar_batches: list[list[Any]] | None = None,
        execute_rows: list[tuple[UUID, int, int, int, int]] | None = None,
        tasks_by_id: dict[UUID, Task] | None = None,
    ) -> None:
        """Configure query responses and capture statements issued."""
        self._parent = parent
        self._scalar_batches = list(scalar_batches or [])
        self._execute_rows = list(execute_rows or [])
        self._tasks_by_id = dict(tasks_by_id or {})
        self.scalar_statements: list[ClauseElement] = []
        self.scalars_statements: list[ClauseElement] = []
        self.execute_statements: list[ClauseElement] = []
        self.get_one_ids: list[UUID] = []

    async def scalar(self, statement: ClauseElement) -> Task | None:
        """Record parent query and return configured parent row."""
        self.scalar_statements.append(statement)
        return self._parent

    async def scalars(self, statement: ClauseElement) -> _FakeScalarsResult:
        """Record batch query and return next queued ORM list."""
        self.scalars_statements.append(statement)
        return _FakeScalarsResult(self._scalar_batches.pop(0))

    async def execute(self, statement: ClauseElement) -> _FakeExecuteResult:
        """Record aggregate query and return queued tuple rows."""
        self.execute_statements.append(statement)
        return _FakeExecuteResult(self._execute_rows)

    async def get_one(self, _model: type[Task], task_id: UUID) -> Task:
        """Record primary-key fetch and return configured Task row."""
        self.get_one_ids.append(task_id)
        return self._tasks_by_id[task_id]


def _task_row(
    *,
    task_id: UUID | None = None,
    contributor_id: str = "contrib-1",
    org: str = "acme",
    name: str = "task-a",
    version: int = 1,
    digest: str = "sha256:parent",
) -> Task:
    """Construct a synthetic Task ORM row."""
    return Task(
        task_id=task_id or uuid4(),
        contributor_id=contributor_id,
        org=org,
        name=name,
        version=version,
        digest=digest,
        created_at=datetime(2026, 12, 1, tzinfo=UTC),
    )


def _draft_row(
    *,
    draft_id: UUID | None = None,
    contributor_id: str = "contrib-2",
    org: str = "acme",
    name: str = "draft-fork",
    revision_id: UUID | None = None,
) -> TaskDraft:
    """Construct a synthetic TaskDraft ORM row."""
    return TaskDraft(
        draft_id=draft_id or uuid4(),
        contributor_id=contributor_id,
        org=org,
        name=name,
        current_revision_id=revision_id or uuid4(),
        created_at=datetime(2026, 12, 1, tzinfo=UTC),
    )


@pytest.mark.anyio
async def test_unedited_forks_checks_storage_only_for_missing_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing versions probe storage once, update `files`, and skip bad lineages."""
    draft_derived = uuid4()
    divergent_lineage = uuid4()
    intact_all_versions = uuid4()
    cached_true = uuid4()
    cached_false = uuid4()
    miss_true = uuid4()
    miss_false = uuid4()

    miss_true_task = _task_row(task_id=miss_true, version=3)
    miss_false_task = _task_row(task_id=miss_false, version=2)
    rows = [
        (draft_derived, 2, 2, 2, 1),
        (divergent_lineage, 3, 3, 2, 0),
        (intact_all_versions, 2, 2, 2, 0),
        (cached_true, 2, 1, 1, 0),
        (cached_false, 2, 1, 1, 0),
        (miss_true, 3, 2, 2, 0),
        (miss_false, 2, 1, 1, 0),
    ]
    fake = _FakeSession(
        execute_rows=rows,
        tasks_by_id={miss_true: miss_true_task, miss_false: miss_false_task},
    )
    session = cast(AsyncSession, fake)
    principal = Principal(user_id="contrib-1", role=Role.CONTRIBUTOR)
    storage = cast(ObjectStorage, AsyncMock())
    probed: list[UUID] = []

    async def fake_holds_origin(
        _sess: AsyncSession, _prin: Principal, _stor: ObjectStorage, fork: Task
    ) -> bool:
        """Record origin-file storage probes and distinguish true vs false forks."""
        probed.append(fork.task_id)
        return fork.task_id == miss_true

    monkeypatch.setattr(fork_lineage, "holds_origin_files", fake_holds_origin)

    cache: dict[UUID, bool] = {cached_true: True, cached_false: False}
    unedited = await fork_lineage.unedited_forks(
        session,
        principal,
        storage,
        [row[0] for row in rows],
        files=cache,
    )

    assert unedited == {intact_all_versions, cached_true, miss_true}
    assert set(fake.get_one_ids) == {miss_true, miss_false}
    assert set(probed) == {miss_true, miss_false}
    assert cache[miss_true] is True
    assert cache[miss_false] is False

    compiled, compiled_params = _compile_sql_with_params(fake.execute_statements[0])
    assert "count(tasks_1.task_id)" in compiled
    assert "count(DISTINCT tasks_1.forked_from_digest)" in compiled
    assert "count(tasks_1.source_draft_revision_id)" in compiled
    assert "tasks_1.org = tasks.org" in compiled
    assert "tasks_1.name = tasks.name" in compiled
    assert "tasks_1.version <= tasks.version" in compiled
    assert "WHERE tasks.task_id = ANY (" in compiled
    assert [row[0] for row in rows] in compiled_params.values()


@pytest.mark.anyio
async def test_unedited_forks_probes_storage_without_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When files=None, deleted-version forks probe storage without populating cache."""
    miss_true = uuid4()
    miss_true_task = _task_row(task_id=miss_true, version=3)
    uncached_fake = _FakeSession(
        execute_rows=[(miss_true, 3, 2, 2, 0)],
        tasks_by_id={miss_true: miss_true_task},
    )
    principal = Principal(user_id="contrib-1", role=Role.CONTRIBUTOR)
    storage = cast(ObjectStorage, AsyncMock())
    probed: list[UUID] = []

    async def fake_holds_origin(
        _sess: AsyncSession, _prin: Principal, _stor: ObjectStorage, fork: Task
    ) -> bool:
        """Record origin-file storage probes."""
        probed.append(fork.task_id)
        return True

    monkeypatch.setattr(fork_lineage, "holds_origin_files", fake_holds_origin)

    uncached = await fork_lineage.unedited_forks(
        cast(AsyncSession, uncached_fake),
        principal,
        storage,
        [miss_true],
        files=None,
    )
    assert uncached == {miss_true}
    assert uncached_fake.get_one_ids == [miss_true]
    assert probed == [miss_true]
    uncached_sql, uncached_params = _compile_sql_with_params(
        uncached_fake.execute_statements[0]
    )
    assert "WHERE tasks.task_id = ANY (" in uncached_sql
    assert [miss_true] in uncached_params.values()


@pytest.mark.anyio
async def test_read_task_forks_raises_when_parent_inaccessible() -> None:
    """read_task_forks raises AuthoringNotFound and scopes lookup for non-admins."""
    target_id = uuid4()
    contrib_fake = _FakeSession(parent=None)
    contrib = Principal(user_id="contrib-1", role=Role.CONTRIBUTOR)

    with pytest.raises(AuthoringNotFound, match=str(target_id)):
        await fork_lineage.read_task_forks(
            cast(AsyncSession, contrib_fake), contrib, target_id
        )

    _assert_contributor_parent_lookup(
        contrib_fake.scalar_statements[0],
        expected_task_id=target_id,
        expected_user_id="contrib-1",
    )


@pytest.mark.anyio
async def test_read_task_forks_scopes_visibility_for_contributors() -> None:
    """Contributors get visibility filters on parent, drafts, and fork tasks."""
    parent = _task_row(contributor_id="contrib-1", digest="sha256:p1")
    draft = _draft_row(contributor_id="contrib-1")
    fork_task = _task_row(contributor_id="other", digest="sha256:child1", version=2)

    contrib_fake = _FakeSession(parent=parent, scalar_batches=[[draft], [fork_task]])
    contrib = Principal(user_id="contrib-1", role=Role.CONTRIBUTOR)
    lineage = await fork_lineage.read_task_forks(
        cast(AsyncSession, contrib_fake), contrib, parent.task_id
    )

    assert lineage == fork_lineage.TaskForkLineage(
        parent_task_id=parent.task_id,
        parent_digest="sha256:p1",
        drafts=(
            fork_lineage.ForkDraftRef(
                draft_id=draft.draft_id,
                contributor_id=draft.contributor_id,
                org=draft.org,
                name=draft.name,
                current_revision_id=draft.current_revision_id,
            ),
        ),
        tasks=(
            fork_lineage.ForkTaskRef(
                task_id=fork_task.task_id,
                contributor_id=fork_task.contributor_id,
                org=fork_task.org,
                name=fork_task.name,
                version=fork_task.version,
                digest=fork_task.digest,
            ),
        ),
    )

    _assert_contributor_parent_lookup(
        contrib_fake.scalar_statements[0],
        expected_task_id=parent.task_id,
        expected_user_id="contrib-1",
    )
    draft_sql, draft_params = _compile_sql_with_params(
        contrib_fake.scalars_statements[0]
    )
    task_sql, task_params = _compile_sql_with_params(contrib_fake.scalars_statements[1])
    assert "task_drafts.forked_from_digest =" in draft_sql
    assert "sha256:p1" in draft_params.values()
    assert "task_drafts.contributor_id =" in draft_sql
    assert "contrib-1" in draft_params.values()
    assert " OR true" not in draft_sql and "true OR " not in draft_sql
    assert (
        "AND NOT (EXISTS (SELECT * FROM tasks WHERE "
        "tasks.source_draft_revision_id = task_drafts.current_revision_id))"
    ) in draft_sql
    assert "tasks.forked_from_digest =" in task_sql
    assert "sha256:p1" in task_params.values()
    assert "tasks.superseded_by_task_id IS NULL" in task_sql
    assert "tasks.contributor_id =" in task_sql
    assert "contrib-1" in task_params.values()
    assert " OR true" not in task_sql and "true OR " not in task_sql


@pytest.mark.anyio
async def test_read_task_forks_grants_admin_full_lineage() -> None:
    """Admins read all descendant drafts and active fork tasks without user scope."""
    parent = _task_row(contributor_id="contrib-1", digest="sha256:p1")
    draft = _draft_row(contributor_id="contrib-2")
    fork_task = _task_row(contributor_id="other", digest="sha256:child1", version=2)

    admin_fake = _FakeSession(parent=parent, scalar_batches=[[draft], [fork_task]])
    admin = Principal(user_id="admin-1", role=Role.ADMIN)
    admin_lineage = await fork_lineage.read_task_forks(
        cast(AsyncSession, admin_fake), admin, parent.task_id
    )
    assert admin_lineage.parent_task_id == parent.task_id
    admin_parent_sql, admin_parent_params = _compile_sql_with_params(
        admin_fake.scalar_statements[0]
    )
    assert "tasks.task_id =" in admin_parent_sql
    assert parent.task_id in admin_parent_params.values()
    admin_draft_sql, admin_draft_params = _compile_sql_with_params(
        admin_fake.scalars_statements[0]
    )
    admin_task_sql, admin_task_params = _compile_sql_with_params(
        admin_fake.scalars_statements[1]
    )
    assert "task_drafts.forked_from_digest =" in admin_draft_sql
    assert "sha256:p1" in admin_draft_params.values()
    assert (
        "AND NOT (EXISTS (SELECT * FROM tasks WHERE "
        "tasks.source_draft_revision_id = task_drafts.current_revision_id))"
    ) in admin_draft_sql
    assert "tasks.forked_from_digest =" in admin_task_sql
    assert "sha256:p1" in admin_task_params.values()
    assert "tasks.superseded_by_task_id IS NULL" in admin_task_sql
    assert "tasks.contributor_id =" not in admin_parent_sql
    assert "task_drafts.contributor_id =" not in admin_draft_sql
    assert "tasks.contributor_id =" not in admin_task_sql


@pytest.mark.anyio
async def test_read_task_forks_lists_drafts_and_tasks_oldest_first() -> None:
    """Drafts and fork tasks are each read by creation time, then by id."""
    parent = _task_row(contributor_id="contrib-1", digest=DIGEST)
    assert is_stored_digest(parent.digest)
    fake = _FakeSession(parent=parent, scalar_batches=[[], []])
    admin = Principal(user_id="admin-1", role=Role.ADMIN)
    await fork_lineage.read_task_forks(cast(AsyncSession, fake), admin, parent.task_id)

    draft_sql, _ = _compile_sql_with_params(fake.scalars_statements[0])
    task_sql, _ = _compile_sql_with_params(fake.scalars_statements[1])
    assert draft_sql.endswith("ORDER BY task_drafts.created_at, task_drafts.draft_id")
    assert task_sql.endswith("ORDER BY tasks.created_at, tasks.task_id")
