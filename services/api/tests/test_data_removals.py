"""A deleted workflow or a closed account: its date, its owner's say, its removal."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from selected_reads_support import passes, selected_rows
from sqlalchemy.dialects import postgresql

from ge_api import deps
from ge_api.db.tables import (
    DataRemoval,
    Identity,
    IdentityDeletion,
    TraceFolder,
    TraceRun,
    User,
    WorkflowRunEvent,
)
from ge_api.routers import workflows
from ge_api.services.data_removals import (
    ACCOUNTS_SINCE,
    KEPT_DAYS,
    date_lane_removal,
    has_blocking_lane_removal,
    has_open_lane_removal,
    kept_workflows,
    open_lane_removals,
    open_lane_removals_by_workflow,
    remove_now,
)
from ge_api.services.worker_wakes import (
    DATA_REMOVALS_SUBJECT,
    RUN_END_EVENTS_SUBJECT,
    wait_for_change,
    worker_wakes,
)
from ge_api.settings import ApiSettings
from ge_core.config import Settings
from ge_core.ports.identity import Principal, Role
from ge_worker import data_removals, run_end_events
from ge_worker.data_removals import (
    DataRemovals,
    build_data_removals,
    date_closed_accounts,
    remove_kept_workflows,
    wake_due_data_removals,
)
from ge_worker.run_end_events import RefinementSender
from ge_worker.service import JobService

NOW = datetime(2026, 12, 24, 6, tzinfo=UTC)
DATE = NOW + timedelta(days=30)
HOUR = timedelta(hours=1)
WORKFLOW = UUID(int=7)
#: Longer than any step here takes, so a wait that nothing ends is a failure.
SOON = 5


class World:
    """Stored removals, the service's answers in order, and a clock the test moves."""

    def __init__(self) -> None:
        """Start with nothing stored and a service that does all it is asked."""
        self.now = NOW
        self.rows: list[Any] = []
        self.sent: list[tuple[datetime, str, dict[str, str]]] = []
        self.answers: list[int | None] = []
        self.wakes = 0
        self.notices: list[str] = []
        self.wait: float | None = None
        self.idle = asyncio.Event()

    def removal(self, **more: Any) -> DataRemoval:
        """One stored removal of Ann's workflow, dated 30 days from NOW."""
        workflow_id = more.get("workflow_id", WORKFLOW)
        default_scope = (
            "account"
            if workflow_id is None
            else ("lane" if more.get("lane") is not None else "workflow")
        )
        row = DataRemoval(
            **{
                "removal_id": UUID(int=len(self.rows) + 1),
                "scope": default_scope,
                "owner_id": "ann",
                "workflow_id": WORKFLOW,
                "lane": None,
                "name": None if default_scope != "workflow" else "Nightly",
                "remove_at": DATE,
                "attempts": 0,
                "created_at": self.now,
            }
            | more
        )
        self.rows.append(row)
        return row

    @asynccontextmanager
    async def session(self) -> AsyncIterator[World]:
        """Lend the one connection."""
        yield self

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[None]:
        """A transaction: its statements act at once."""
        yield

    async def commit(self) -> None:
        """What is written is there already."""

    async def get(self, _table: Any, key: UUID, **_lock: Any) -> DataRemoval | None:
        """The stored row *key*."""
        return next(
            (
                row
                for row in self.rows
                if isinstance(row, DataRemoval) and row.removal_id == key
            ),
            None,
        )

    async def scalars(self, statement: Any) -> list[Any]:
        """The first value of each row a read finds, once where it is DISTINCT."""
        if isinstance(statement, sa.CompoundSelect):
            found = [
                row[0]
                for part in statement.selects
                for row in selected_rows(part, self.rows, now=self.now)
            ]
            return list(dict.fromkeys(found))
        once, statement = statement._distinct, statement._generate()
        statement._distinct = False
        found = [row[0] for row in selected_rows(statement, self.rows, now=self.now)]
        return list(dict.fromkeys(found)) if once else found

    async def scalar(self, statement: Any) -> Any:
        """The first value a read finds, or bring the rows an update picks forward to
        now, with what else it sets, and give the first one's id."""
        if not isinstance(statement, sa.Update):
            return next(iter(await self.scalars(statement)), None)
        values = {column.key: value for column, value in statement._values.items()}
        assert str(values.pop("remove_at").compile(dialect=postgresql.dialect())) == (
            "least(data_removals.remove_at, now())"
        )
        picked = [
            row
            for row in self.rows
            if isinstance(row, DataRemoval) and passes(row, statement)
        ]
        for row in picked:
            row.remove_at = min(row.remove_at, self.now)
            for name, value in values.items():
                setattr(row, name, value.value)
        return picked[0].removal_id if picked else None

    async def execute(self, statement: Any) -> Any:
        """Store what an insert gives, update or drop picked rows, or record wakes."""
        if isinstance(statement, sa.sql.dml.Delete):
            picked = sa.select(DataRemoval).where(statement.whereclause)
            gone = await self.scalars(picked)
            self.rows = [row for row in self.rows if row not in gone]
            return None
        if isinstance(statement, sa.Update):
            model = (
                WorkflowRunEvent
                if statement.table.name == "workflow_run_events"
                else DataRemoval
            )
            picked = await self.scalars(sa.select(model).where(statement.whereclause))
            for row in picked:
                for column, value in statement._values.items():
                    setattr(row, column.key, getattr(value, "value", None))
            return None
        if isinstance(statement, sa.sql.dml.Insert):
            entries = (
                statement._multi_values[0]
                if statement._multi_values
                else [statement._values]
            )
            for values in entries:
                raw = {
                    column.key: getattr(value, "value", value)
                    for column, value in values.items()
                }
                scope = raw.get("scope") or (
                    "account" if raw.get("workflow_id") is None else "workflow"
                )
                if scope == "lane" and any(
                    isinstance(row, DataRemoval)
                    and row.scope == "lane"
                    and row.owner_id == raw["owner_id"]
                    and row.workflow_id == raw["workflow_id"]
                    and row.lane == raw["lane"]
                    and row.removed_at is None
                    for row in self.rows
                ):
                    continue
                self.removal(
                    scope=scope,
                    owner_id=raw["owner_id"],
                    workflow_id=raw.get("workflow_id"),
                    lane=raw.get("lane"),
                    name=raw.get("name"),
                    remove_at=(
                        self.now
                        if scope == "lane"
                        else self.now + timedelta(days=KEPT_DAYS)
                    ),
                )
            return None
        if isinstance(statement, sa.Select) and "pg_notify" not in str(statement):
            return selected_rows(statement, self.rows, now=self.now)
        params = list(statement.compile(dialect=postgresql.dialect()).params.values())
        for value in params:
            if isinstance(value, list):
                self.notices.extend(value)
            elif isinstance(value, str):
                self.notices.append(value)
        if DATA_REMOVALS_SUBJECT in params:
            self.wakes += 1
        return None

    async def answer(self, request: httpx.Request) -> httpx.Response:
        """The service's side: note the call, and give the next answer."""
        self.sent.append((self.now, request.url.path, json.loads(request.content)))
        await asyncio.sleep(0)
        status = self.answers.pop(0) if self.answers else 200
        if status is None:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(status)

    async def at(self, moment: datetime) -> list[str]:
        """What is sent when the worker wakes at *moment*, once it has nothing to do."""
        self.now, before = moment, len(self.sent)
        self.idle.clear()
        worker_wakes.receive(None, 0, "", DATA_REMOVALS_SUBJECT)
        async with asyncio.timeout(SOON):
            await self.idle.wait()
        return [path.removeprefix("/removals/") for _, path, _ in self.sent[before:]]


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    """A world with the worker's loop at work on it, which waits for wakes only."""
    world = World()
    removals = DataRemovals(
        world.session,  # type: ignore[arg-type]
        RefinementSender("https://r.test", None, httpx.MockTransport(world.answer)),
        clock=lambda: world.now,
    )

    async def wait(changed: asyncio.Event, stop: asyncio.Event, delay: Any) -> None:
        """Note the wait asked for, and say when no call is open."""
        world.wait = delay
        if not removals._sending:
            world.idle.set()
        await wait_for_change(changed, stop, None)

    monkeypatch.setattr(run_end_events, "wait_for_change", wait)
    stop = asyncio.Event()
    task = asyncio.create_task(removals.run(stop))
    yield world
    stop.set()
    async with asyncio.timeout(SOON):
        await task


async def test_a_deleted_workflow_is_stopped_at_once_and_removed_on_its_date(
    world: World,
) -> None:
    """The worker sleeps until the date, and then keeps only that it was removed."""
    row = world.removal()
    assert await world.at(NOW) == ["stop"]
    assert (row.stopped_at, world.wait) == (NOW, timedelta(days=30).total_seconds())
    assert await world.at(DATE - timedelta(seconds=1)) == []
    assert await world.at(DATE) == ["remove"]
    assert (row.removed_at, row.name) == (DATE, None)
    assert await world.at(DATE + HOUR) == []
    body = {"type": "workflow", "owner": "ann", "workflow": str(WORKFLOW)}
    assert [sent for _, _, sent in world.sent] == [body, body]


async def test_a_closed_account_is_removed_whole(world: World) -> None:
    """The service refuses an account's body that names a workflow."""
    world.removal(workflow_id=None, name=None, stopped_at=NOW - HOUR, remove_at=NOW)
    assert await world.at(NOW) == ["remove"]
    assert world.sent[0][2] == {"type": "account", "owner": "ann"}


async def test_a_deleted_lane_is_stopped_and_removed_and_wakes_run_end_events(
    world: World,
) -> None:
    """A lane removal stops at once, waits an hour, scrubs lane, and wakes events."""
    world.rows.append(TraceFolder(folder_id=WORKFLOW, owner_id="ann", name="Nightly"))
    recreated = TraceRun(
        run_id=UUID(int=90),
        workflow_id=WORKFLOW,
        lane="mac",
        name="Run 90",
        folder="run-90",
        started_at=NOW,
        last_event_at=NOW,
        ended_at=NOW,
    )
    held_event = WorkflowRunEvent(
        event_id=UUID(int=91),
        workflow_id=WORKFLOW,
        run_id=recreated.run_id,
        at=NOW,
        ended_at=NOW,
        attempts=2,
        next_attempt_at=NOW + timedelta(hours=6),
    )
    other_run = TraceRun(
        run_id=UUID(int=92),
        workflow_id=WORKFLOW,
        lane="linux",
        name="Run 92",
        folder="run-92",
        started_at=NOW,
        last_event_at=NOW,
        ended_at=NOW,
    )
    other_event = WorkflowRunEvent(
        event_id=UUID(int=93),
        workflow_id=WORKFLOW,
        run_id=other_run.run_id,
        at=NOW,
        ended_at=NOW,
        attempts=2,
        next_attempt_at=NOW + timedelta(hours=6),
    )
    world.rows += [recreated, held_event, other_run, other_event]
    row = world.removal(scope="lane", lane="mac", name=None, remove_at=NOW)
    assert await world.at(NOW) == ["stop"]
    assert (row.stopped_at, world.wait) == (NOW, HOUR.total_seconds())
    assert f"refinement:{WORKFLOW}" in world.notices
    assert RUN_END_EVENTS_SUBJECT not in world.notices
    assert await world.at(NOW + HOUR - timedelta(seconds=1)) == []
    world.notices.clear()
    assert await world.at(NOW + HOUR) == ["remove"]
    assert (row.removed_at, row.lane, row.name) == (NOW + HOUR, None, None)
    assert held_event.next_attempt_at is None
    assert other_event.next_attempt_at == NOW + timedelta(hours=6)
    assert f"refinement:{WORKFLOW}" in world.notices
    assert "refinement_evals:ann" in world.notices
    assert RUN_END_EVENTS_SUBJECT in world.notices
    body = {"type": "lane", "owner": "ann", "workflow": str(WORKFLOW), "lane": "mac"}
    assert [sent for _, _, sent in world.sent] == [body, body]


async def test_a_lane_removal_never_triggers_kept_workflow_deletion_or_kept_routes(
    world: World, traces: dict[str, list[int]]
) -> None:
    """Lane removals stay separate from 30-day workflow retention and kept APIs."""
    world.rows.append(
        TraceFolder(folder_id=WORKFLOW, former_owner_id="ann", name="Nightly")
    )
    world.removal(scope="lane", lane="mac", remove_at=NOW)
    world.removal(scope="workflow", remove_at=DATE)
    assert await remove_kept_workflows(world.session) == 0  # type: ignore[arg-type]
    assert traces["removed"] == []
    assert [r.workflow_id for r in await kept_workflows(world, "ann")] == [WORKFLOW]  # type: ignore[arg-type]
    world.rows = [r for r in world.rows if getattr(r, "scope", None) != "workflow"]
    assert await remove_now(world, "ann", WORKFLOW) is False  # type: ignore[arg-type]


async def test_open_lane_removal_helpers_ignore_completed_and_other_workflows() -> None:
    """Lane removal lookups return only open rows for the requested workflow."""
    world = World()
    other = UUID(int=8)
    await date_lane_removal(world, "ann", WORKFLOW, "mac")  # type: ignore[arg-type]
    await date_lane_removal(world, "ann", WORKFLOW, "mac")  # type: ignore[arg-type]
    world.removal(scope="lane", workflow_id=WORKFLOW, lane="done", removed_at=NOW)
    world.removal(scope="lane", workflow_id=other, lane="linux", remove_at=NOW)
    world.removal(scope="workflow", workflow_id=WORKFLOW, remove_at=DATE)

    assert await open_lane_removals(world, WORKFLOW) == {"mac"}  # type: ignore[arg-type]
    assert await open_lane_removals_by_workflow(world, [WORKFLOW, other]) == {  # type: ignore[arg-type]
        WORKFLOW: {"mac"},
        other: {"linux"},
    }
    assert await has_open_lane_removal(world, WORKFLOW, "mac") is True  # type: ignore[arg-type]
    assert await has_open_lane_removal(world, WORKFLOW, "done") is False  # type: ignore[arg-type]
    assert await has_open_lane_removal(world, WORKFLOW, "linux") is False  # type: ignore[arg-type]
    assert await has_open_lane_removal(world, WORKFLOW, "") is False  # type: ignore[arg-type]
    assert await has_blocking_lane_removal(world, WORKFLOW, ("mac",)) is True  # type: ignore[arg-type]
    assert await has_blocking_lane_removal(world, WORKFLOW, ("linux",)) is False  # type: ignore[arg-type]
    assert (
        await has_blocking_lane_removal(world, WORKFLOW, (), workflow_wide=True)  # type: ignore[arg-type]
        is True
    )
    assert (
        await has_blocking_lane_removal(world, UUID(int=99), (), workflow_wide=True)  # type: ignore[arg-type]
        is False
    )
    assert world.wakes == 2


async def test_date_lane_removal_uses_literal_partial_index_predicate() -> None:
    """ON CONFLICT index_where must emit literal SQL so Postgres matches the index."""
    executed: list[Any] = []

    class _Recorder:
        async def execute(self, stmt: Any) -> None:
            executed.append(stmt)

    await date_lane_removal(_Recorder(), "ann", WORKFLOW, "mac")  # type: ignore[arg-type]
    sql = str(executed[0].compile(dialect=postgresql.dialect()))
    assert "ON CONFLICT (owner_id, workflow_id, lane) " in sql
    assert "WHERE scope = 'lane' AND removed_at IS NULL DO NOTHING" in sql


async def test_an_account_opened_again_is_left_alone(world: World) -> None:
    """An operator can take a deletion back, and its date must not outlive it."""
    row = world.removal(workflow_id=None, name=None, remove_at=NOW)
    world.rows += [
        User(user_id="ann"),
        Identity(provider="workos", subject="new", user_id="ann"),
    ]
    assert await world.at(NOW) == []
    closed_again = NOW + HOUR
    deletion = IdentityDeletion(
        provider="workos", subject="new", deleted_at=NOW, recorded_at=closed_again
    )
    world.rows.append(deletion)
    assert await world.at(closed_again) == []
    row.created_at = closed_again
    assert await world.at(closed_again) == ["stop"]
    assert row.stopped_at == closed_again


async def test_nothing_is_removed_within_an_hour_of_the_stop(world: World) -> None:
    """A stopped job can write as long as its last storage token lives, also when the
    owner asked for the removal at once."""
    world.removal(remove_at=NOW)
    assert await world.at(NOW) == ["stop"]
    assert world.wait == HOUR.total_seconds()
    assert await world.at(NOW + HOUR - timedelta(seconds=1)) == []
    assert await world.at(NOW + HOUR) == ["remove"]


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (202, "stopping"),
        (401, "not_allowed"),
        (422, "not_understood"),
        (503, "try_later"),
        (None, "no_answer"),
    ],
)
async def test_every_answer_but_done_is_asked_again(
    world: World, status: int | None, error: str
) -> None:
    """After 5 and then 10 seconds, with the reason kept until the call is done."""
    row = world.removal()
    world.answers = [status, status]
    assert await world.at(NOW) == ["stop"]
    assert (row.attempts, row.last_error, world.wait) == (1, error, 5)
    assert await world.at(NOW + timedelta(seconds=4)) == []
    assert await world.at(NOW + timedelta(seconds=5)) == ["stop"]
    assert (row.attempts, world.wait, row.stopped_at) == (2, 10, None)
    assert await world.at(NOW + timedelta(seconds=15)) == ["stop"]
    assert (row.attempts, row.last_error, row.next_attempt_at) == (0, None, None)


async def test_a_job_open_at_the_removal_is_stopped_first(world: World) -> None:
    """The service deleted nothing, so it is stopped and given its hour again."""
    row = world.removal(stopped_at=NOW, remove_at=NOW)
    world.answers = [409]
    assert await world.at(NOW + HOUR) == ["remove"]
    assert (row.stopped_at, row.last_error) == (None, "not_stopped")
    again = NOW + HOUR + timedelta(seconds=5)
    assert await world.at(again) == ["stop"]
    assert await world.at(again + HOUR) == ["remove"]
    assert row.removed_at == again + HOUR


def _account(who: str, *deleted: datetime | None) -> list[Any]:
    """A person with one sign-in for each of *deleted*, its deletion's time or None."""
    rows: list[Any] = [User(user_id=who)]
    for number, at in enumerate(deleted):
        name = {"provider": "workos", "subject": f"{who}-{number}"}
        rows.append(Identity(user_id=who, **name))
        if at is not None:
            rows.append(IdentityDeletion(deleted_at=at, recorded_at=at, **name))
    return rows


@pytest.fixture
def traces(world: World, monkeypatch: pytest.MonkeyPatch) -> dict[str, list[int]]:
    """The workflows closed and removed, by number; what either writes is tested with
    the deletion."""
    done: dict[str, list[int]] = {"closed": [], "removed": []}

    async def close(_session: Any, folder: TraceFolder) -> None:
        """Take the workflow from its owner."""
        done["closed"].append(folder.folder_id.int)
        folder.owner_id, folder.former_owner_id = None, folder.owner_id

    async def remove(_session: Any, folder_id: UUID) -> None:
        """Delete the workflow's row."""
        done["removed"].append(folder_id.int)
        world.rows = [
            row for row in world.rows if getattr(row, "folder_id", None) != folder_id
        ]

    monkeypatch.setattr(data_removals, "close_trace_folder", close)
    monkeypatch.setattr(data_removals, "remove_trace_folder", remove)
    return done


async def test_each_closed_account_is_dated_once(
    world: World, traces: dict[str, list[int]]
) -> None:
    """With the date nobody can open its workflows. An account closed before the guide
    said so keeps its own open, also when a second sign-in goes."""
    world.now, early = ACCOUNTS_SINCE, ACCOUNTS_SINCE - timedelta(seconds=1)
    world.rows = [
        *_account("ann", None, ACCOUNTS_SINCE),
        *_account("bob", ACCOUNTS_SINCE),
        *_account("cleo", None),
        *_account("dan", early),
        *_account("eve", early, ACCOUNTS_SINCE),
    ]
    world.removal()
    world.removal(owner_id="bob", workflow_id=None)
    world.rows += [
        TraceFolder(folder_id=WORKFLOW, former_owner_id="ann"),
        TraceFolder(folder_id=UUID(int=8), owner_id="ann"),
        TraceFolder(folder_id=UUID(int=9), owner_id="ann"),
        TraceFolder(folder_id=UUID(int=10), owner_id="cleo"),
        TraceFolder(folder_id=UUID(int=11), owner_id="dan"),
        TraceFolder(folder_id=UUID(int=12), owner_id="eve"),
    ]

    assert await date_closed_accounts(world.session) == 1  # type: ignore[arg-type]
    assert await date_closed_accounts(world.session) == 0  # type: ignore[arg-type]

    dated = [row for row in world.rows if isinstance(row, DataRemoval)]
    assert [row.owner_id for row in dated if row.workflow_id is None] == ["bob", "ann"]
    assert world.wakes == 1
    assert traces["closed"] == [8, 9]


async def test_the_traces_of_deleted_data_go_on_its_date(
    world: World, traces: dict[str, list[int]]
) -> None:
    """The app's own part, which waits for no answer of the service's; an account opened
    again keeps its workflows, closed again or not, but not one deleted before."""
    owners = ("ann", "ann", "bob", "bob", "cleo", "cleo", "eve")
    for number, owner in enumerate(owners, 1):
        world.rows.append(
            TraceFolder(folder_id=UUID(int=number), former_owner_id=owner)
        )
    world.rows.append(TraceFolder(folder_id=UUID(int=8), owner_id="dan"))
    for person in (("bob", NOW), ("cleo", None), ("eve", NOW + HOUR)):
        world.rows += _account(*person)
    world.removal(workflow_id=UUID(int=1))
    world.removal(workflow_id=UUID(int=2), remove_at=DATE + timedelta(seconds=1))
    for who in ("bob", "cleo", "eve"):
        world.removal(owner_id=who, workflow_id=None)
    world.removal(owner_id="bob", workflow_id=UUID(int=3))
    world.removal(owner_id="cleo", workflow_id=UUID(int=6))
    world.now = DATE

    assert await remove_kept_workflows(world.session) == 4  # type: ignore[arg-type]

    assert traces["removed"] == [1, 3, 4, 6]


async def test_a_workflow_that_cannot_be_removed_holds_up_no_other(
    world: World, traces: dict[str, list[int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is tried again with the next reconcile; the ones after it go now."""
    world.now, remove = DATE, data_removals.remove_trace_folder
    for number in (1, 2, 3):
        workflow = UUID(int=number)
        world.rows.append(TraceFolder(folder_id=workflow, former_owner_id="ann"))
        world.removal(workflow_id=workflow)

    async def refuse_first(session: Any, folder_id: UUID) -> None:
        """Fail for the first workflow only."""
        if folder_id.int == 1:
            raise RuntimeError("refused")
        await remove(session, folder_id)

    monkeypatch.setattr(data_removals, "remove_trace_folder", refuse_first)

    assert await remove_kept_workflows(world.session) == 2  # type: ignore[arg-type]

    assert traces["removed"] == [2, 3]


@pytest.mark.parametrize("removed_at", [None, ACCOUNTS_SINCE])
async def test_an_account_opened_again_loses_its_date(
    world: World, removed_at: datetime | None
) -> None:
    """Closed again, it gets 30 days of its own and is asked for again, also when both
    happened since the last reconcile."""
    world.now = ACCOUNTS_SINCE
    kept = world.removal()
    gone = world.removal(owner_id="hard-deleted", workflow_id=None)
    for who in ("ann", "bob"):
        world.removal(owner_id=who, workflow_id=None, removed_at=removed_at)
    world.now += timedelta(days=40)
    world.rows += _account("ann", None) + _account("bob", world.now)

    assert await date_closed_accounts(world.session) == 1  # type: ignore[arg-type]

    dated = [row for row in world.rows if isinstance(row, DataRemoval)]
    assert dated[:2] == [kept, gone]
    (again,) = dated[2:]
    assert (again.owner_id, again.remove_at, again.removed_at) == (
        "bob",
        world.now + timedelta(days=30),
        None,
    )


@pytest.mark.parametrize(
    ("more", "woken"),
    [
        ({}, 1),
        ({"next_attempt_at": NOW + timedelta(seconds=1)}, 0),
        ({"stopped_at": NOW - HOUR}, 0),
        ({"stopped_at": NOW - HOUR, "remove_at": NOW}, 1),
        ({"stopped_at": NOW, "remove_at": NOW}, 0),
        ({"stopped_at": NOW - HOUR, "remove_at": NOW, "removed_at": NOW}, 0),
    ],
)
async def test_the_reconcile_wakes_only_for_a_removal_that_is_due(
    world: World, more: dict[str, Any], woken: int
) -> None:
    """A lost wake is sent again; a removal with a time ahead has its own."""
    world.removal(**more)
    found = await wake_due_data_removals(world.session, lambda: NOW)  # type: ignore[arg-type]
    assert (found, world.wakes) == (woken, woken)


@pytest.mark.parametrize(
    ("environment", "address", "database", "sends"),
    [
        ("prod", "https://r.test", "ge", True),
        ("prod", "", "ge", False),
        ("local", "http://localhost:8080", "ge", False),
        ("local", "http://localhost:8080", "ge_test_dev_ann", True),
    ],
)
async def test_only_the_worker_whose_database_it_is_asks_its_service(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    environment: str,
    address: str,
    database: str,
    sends: bool,
) -> None:
    """A local worker on production's database would have its own service answer for
    production's, which then is never asked. It wakes nobody for one either."""
    api = ApiSettings(
        _env_file=None,
        database_url=f"postgresql+asyncpg://ge:ge@localhost:5432/{database}",
        cloud_sql_instance="",
        refinement_service_url=address,
        refinement_service_audience="",
    )
    identity = {"backend": "oidc" if environment == "prod" else "dev_header"}
    settings = Settings(
        _env_file=None,
        environment_name=environment,
        identity=identity,  # type: ignore[arg-type]
    )
    monkeypatch.setattr("ge_worker.service.get_api_settings", lambda: api)
    service = object.__new__(JobService)
    service._services = SimpleNamespace(settings=settings)  # type: ignore[assignment]
    service._sessionmaker = world.session  # type: ignore[assignment]
    world.removal()
    built = build_data_removals(api, settings, None)  # type: ignore[arg-type]
    assert (built is not None) == sends
    assert (await service.wake_data_removals(), world.wakes) == (int(sends), int(sends))


async def test_removing_it_now_does_not_wait_for_the_next_try(world: World) -> None:
    """The service was away for hours when its owner asks, and is back: it still stops a
    job, and is asked again after seconds."""
    row = world.removal(attempts=13, next_attempt_at=NOW + 6 * HOUR)
    assert await world.at(NOW) == []
    assert await remove_now(world, "ann", WORKFLOW)  # type: ignore[arg-type]
    world.answers = [202]
    assert await world.at(NOW) == ["stop"]
    stopped = NOW + timedelta(seconds=5)
    assert await world.at(stopped) == ["stop"]
    assert await world.at(stopped + HOUR) == ["remove"]
    assert row.removed_at == stopped + HOUR


async def test_only_its_owner_lists_a_deleted_workflow_and_removes_it_sooner() -> None:
    """Nobody else learns that there is one, and none is listed once its date came."""
    world = World()
    row, gone = world.removal(), UUID(int=8)
    world.removal(workflow_id=gone, remove_at=NOW, removed_at=NOW)
    world.removal(workflow_id=None, name=None)

    async def call(who: str, method: str, path: str) -> httpx.Response:
        """The app's answer to *who*."""
        app = FastAPI()
        app.include_router(workflows.router)
        app.dependency_overrides[deps.get_current_user] = lambda: Principal(
            user_id=who, role=Role.ADMIN if who == "admin" else Role.CONTRIBUTOR
        )
        app.dependency_overrides[deps.get_session] = lambda: world
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            return await client.request(method, f"/workflows/{path}")

    for other in ("bob", "admin"):
        assert (await call(other, "GET", "kept")).json() == []
        assert (await call(other, "DELETE", f"{WORKFLOW}/kept")).status_code == 404
    assert (await call("ann", "GET", "kept")).json() == [
        {
            "workflow_id": str(WORKFLOW),
            "name": "Nightly",
            "remove_at": "2027-01-23T06:00:00Z",
        }
    ]
    assert (await call("ann", "DELETE", f"{gone}/kept")).status_code == 404
    assert (row.remove_at, world.wakes) == (DATE, 0)
    assert (await call("ann", "DELETE", f"{WORKFLOW}/kept")).status_code == 204
    assert (row.remove_at, world.wakes) == (NOW, 1)
    assert (await call("ann", "GET", "kept")).json() == []
