"""The activity row beside a stored summary: a control's answer is calculated under the
group's lock, worker start fills missing rows, and the trigger watches what it reads."""

from __future__ import annotations

import re
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql
from test_private_family_trigger_registry import VERSIONS_DIR, _load_module

from ge_api.db.tables import RunGroup, RunGroupSummaryAsk
from ge_api.services import run_group_summaries as summaries
from ge_api.services.run_groups import RunGroupNotFound
from ge_core.ports.identity import Principal, Role

OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)


def _sql(statement: Any) -> str:
    """The statement as PostgreSQL receives it, its values inline."""
    return str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


class _Control:
    """A session that records, in order, what a control's answer does."""

    def __init__(self, group: object | None) -> None:
        """Hold *group* as the committed row, None when it was deleted."""
        self.group = group
        self.steps: list[str] = []

    async def execute(self, statement: Any) -> None:
        """Record the lock; nothing else here runs a bare statement."""
        assert "pg_advisory_xact_lock(1525, " in _sql(statement)
        self.steps.append("lock")

    async def get(self, model: type, _key: UUID, **options: Any) -> object | None:
        """Record a read of the group, naming one that keeps the old object."""
        assert model is RunGroup
        fresh = options.get("populate_existing")
        self.steps.append("reload" if fresh else "stale read")
        return self.group

    async def scalar(self, statement: Any) -> bool:
        """This group's jobs are intact, so the control can store its answer."""
        assert "purged_at IS NOT NULL" in _sql(statement)
        return False

    def add(self, row: object) -> None:
        """Record the ask."""
        assert isinstance(row, RunGroupSummaryAsk)
        self.steps.append("ask")

    async def commit(self) -> None:
        """Record the commit that releases the lock."""
        self.steps.append("commit")


async def test_a_control_calculates_its_answer_under_the_groups_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pass that commits first is read, so its newer row is never written over."""
    group = MagicMock(group_id=uuid4())
    session, answer = _Control(group), object()

    async def read(_session: object, group_id: UUID, principal: Principal) -> object:
        """Record the calculation."""
        assert (group_id, principal) == (group.group_id, OWNER)
        session.steps.append("read")
        return answer

    async def store(_session: object, stored: object, value: object) -> None:
        """Record the write."""
        assert (stored, value) == (group, answer)
        session.steps.append("store")

    monkeypatch.setattr(summaries, "read_run_group", read)
    monkeypatch.setattr(summaries, "store_run_group", store)

    returned = await summaries.store_answer(session, group.group_id, OWNER)  # type: ignore[arg-type]

    assert returned is answer
    assert session.steps == ["lock", "reload", "read", "store", "ask", "commit"]


async def test_a_control_on_a_group_deleted_meanwhile_stores_nothing() -> None:
    """The group can go between the control's commit and the lock: the route's 404."""
    session = _Control(None)
    with pytest.raises(RunGroupNotFound):
        await summaries.store_answer(session, uuid4(), OWNER)  # type: ignore[arg-type]
    assert not {"store", "ask", "commit"} & set(session.steps)


class _Database:
    """Summaries with no activity row, and the transactions a fill commits."""

    def __init__(self, missing: list[UUID], fail_on: UUID | None = None) -> None:
        """Start with *missing* rows to fill; the write of *fail_on* fails once."""
        self.missing = missing
        self.fail_on = fail_on
        self.committed: list[list[str]] = []

    def __call__(self) -> _Fill:
        """Open a session, as a session factory does."""
        return _Fill(self)


class _Fill:
    """One session of a fill: its statements count only once its transaction ends."""

    def __init__(self, database: _Database) -> None:
        """Start with no statement run."""
        self.database = database
        self.ran: list[str] = []

    async def __aenter__(self) -> _Fill:
        """Open the session."""
        return self

    async def __aexit__(self, *_: object) -> None:
        """Close the session."""

    def begin(self) -> _Transaction:
        """Open a transaction whose statements commit together."""
        return _Transaction(self)

    async def scalars(self, statement: Any) -> list[UUID]:
        """The groups still missing a row, in the order the statement asks for."""
        sql = _sql(statement)
        assert "ORDER BY run_group_summaries.group_id" in sql
        assert "custom_benchmark_id IS NOT NULL" in sql
        return sorted(self.database.missing)

    async def execute(self, statement: Any) -> None:
        """Record a lock or a write of one group, failing the chosen write once."""
        sql = _sql(statement)
        [group] = [each for each in self.database.missing if str(each) in sql]
        if "store_run_group_activity(" not in sql:
            assert "FOR NO KEY UPDATE" in sql
            self.ran.append("lock")
            return
        if group == self.database.fail_on:
            self.database.fail_on = None
            raise ConnectionError("the worker stopped")
        self.ran.append(str(group))


class _Transaction:
    """Commits a session's statements on a clean exit, and drops them on an error."""

    def __init__(self, session: _Fill) -> None:
        """Belong to *session*."""
        self.session = session

    async def __aenter__(self) -> None:
        """Begin."""

    async def __aexit__(self, error: type[BaseException] | None, *_: object) -> None:
        """Keep the statements, and the groups they filled, only without an error."""
        if error is None and self.session.ran:
            database = self.session.database
            database.committed.append(self.session.ran)
            database.missing = [
                each for each in database.missing if str(each) not in self.session.ran
            ]


async def test_an_interrupted_fill_resumes_with_the_groups_it_had_not_reached() -> None:
    """Each group commits alone under its summary's lock, so a stop loses one group."""
    first, second, third = sorted(uuid4() for _ in range(3))
    database = _Database([third, first, second], fail_on=second)

    with pytest.raises(ConnectionError):
        await summaries.fill_activity(database)  # type: ignore[arg-type]
    assert database.committed == [["lock", str(first)]]

    await summaries.fill_activity(database)  # type: ignore[arg-type]
    assert database.committed[1:] == [["lock", str(second)], ["lock", str(third)]]


async def test_worker_start_fills_activity_after_the_keys_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fill holds no global key lock: it starts once that transaction has ended."""
    steps: list[str] = []
    session = AsyncMock()
    transaction = MagicMock()
    transaction.__aenter__ = AsyncMock()
    transaction.__aexit__ = AsyncMock(side_effect=lambda *_: steps.append("commit"))
    session.begin = MagicMock(return_value=transaction)
    factory = MagicMock()
    factory.return_value.__aenter__ = AsyncMock(return_value=session)
    factory.return_value.__aexit__ = AsyncMock(return_value=None)
    monkeypatch.setattr(
        summaries, "_key", AsyncMock(side_effect=lambda *_: steps.append("keys"))
    )
    monkeypatch.setattr(
        summaries,
        "fill_activity",
        AsyncMock(side_effect=lambda _: steps.append("fill")),
    )

    await summaries.ask_for_stale_rows(factory)

    assert steps == ["keys", "commit", "fill"]


def test_the_trigger_watches_every_summary_column_the_projection_reads() -> None:
    """A column passed to the function and not watched would leave a stale row."""
    module = _load_module(VERSIONS_DIR / "20261230_run_group_activity.py")
    op = MagicMock()
    with patch.object(module, "op", op):
        module.upgrade()
    sent = [" ".join(str(call.args[0]).split()) for call in op.execute.call_args_list]
    [call] = [
        each for sql in sent for each in re.findall(r"PERFORM \w+\(([^)]*)\)", sql)
    ]
    [watched] = [
        each for sql in sent for each in re.findall(r"UPDATE OF (.+?) ON run_", sql)
    ]
    read = {each.strip().removeprefix("NEW.") for each in call.split(",")}
    assert read - {"group_id"} == {each.strip() for each in watched.split(",")}
