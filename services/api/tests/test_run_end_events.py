"""The run-ended events' delivery: order, waits, answers, and who signs a call."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
from selected_reads_support import bound, passes, selected_rows

from ge_api.db.tables import DataRemoval, TraceFolder, TraceRun, WorkflowRunEvent
from ge_api.services.worker_wakes import wait_for_change, worker_wakes
from ge_api.settings import ApiSettings
from ge_core.config import IdentityBackend, IdentitySettings, Settings
from ge_worker import run_end_events
from ge_worker.run_end_events import (
    RefinementSender,
    RunEndEvents,
    build_run_end_events,
    wake_due_run_end_events,
    worker_identity,
)
from ge_worker.service import JobService

NOW = datetime(2026, 12, 23, 6, tzinfo=UTC)
URL = "https://refinement.test"
ID_TOKEN = "e30.eyJleHAiOjQxMDI0NDQ4MDB9.c2ln"
#: Longer than any step here takes, so a wait that nothing ends is a failure.
SOON = 5


class World:
    """Rows judged by the sender's own statements, a service whose answers a test sets,
    and a clock that only the test moves."""

    def __init__(self) -> None:
        """Start with no workflow and a service that takes everything."""
        self.now = NOW
        self.rows: list[Any] = []
        self.notices: list[str] = []
        self.open = 0
        #: Each event as sent, and each owner's status to answer with.
        self.sent: list[dict[str, Any]] = []
        self.headers: list[httpx.Headers] = []
        self.status: dict[str, int | None] = {}
        self.held: dict[str, asyncio.Event] = {}
        self.delays: list[float | None] = []
        #: The event numbers each update changed, and how many rows each read gave.
        self.written: list[list[int]] = []
        self.read: list[int] = []
        self.pass_ended = asyncio.Event()

    def event(self, number: int, owner: str = "ann", **more: Any) -> WorkflowRunEvent:
        """Event *number*, of its own run, taken *number* minutes after NOW - 1 h."""
        workflow = UUID(int=sum(owner.encode()))
        if not any(getattr(row, "folder_id", None) == workflow for row in self.rows):
            self.rows.append(TraceFolder(folder_id=workflow, owner_id=owner))
        at = NOW - timedelta(minutes=60 - number)
        run = TraceRun(
            run_id=UUID(int=1000 + number),
            workflow_id=workflow,
            lane="mac",
            name=f"Run {number}",
            folder=f"run-{number}",
            started_at=at - timedelta(minutes=30),
            ended_at=None,  # Reopened since: the event's own end is what is sent.
        )
        event = WorkflowRunEvent(
            **{
                "event_id": UUID(int=number),
                "workflow_id": workflow,
                "run_id": run.run_id,
                "at": at,
                "ended_at": at - timedelta(minutes=1),
                "attempts": 0,
            }
            | more
        )
        self.rows += [run, event]
        return event

    @asynccontextmanager
    async def session(self) -> AsyncIterator[World]:
        """Lend a connection until it is given back."""
        self.open += 1
        try:
            yield self
        finally:
            self.open -= 1

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[None]:
        """A transaction: its statements act at once."""
        yield

    async def execute(self, statement: Any) -> Any:
        """The rows a read finds, or the change a write or a notice makes."""
        if isinstance(statement, sa.Update):
            return self._update(statement)
        if "pg_notify" in str(statement):
            for value in bound(statement):
                self.notices += value if isinstance(value, list) else [value]
            return None
        found = selected_rows(statement, self.rows, now=self.now)
        self.read.append(len(found))
        return SimpleNamespace(
            all=lambda: found, one_or_none=lambda: found[0] if found else None
        )

    async def scalar(self, statement: Any) -> Any:
        """The first value a read finds, or the id of the event a write changed."""
        if isinstance(statement, sa.Update):
            changed = self._update(statement)
            return changed[0].event_id if changed else None
        found = selected_rows(statement, self.rows, now=self.now)
        return found[0][0] if found else None

    async def scalars(self, statement: Any) -> list[Any]:
        """The first values of rows selected for notice recipients."""
        return [row[0] for row in selected_rows(statement, self.rows, now=self.now)]

    def _update(self, statement: Any) -> list[WorkflowRunEvent]:
        """Change the events the statement's own condition picks."""
        folders = [row for row in self.rows if isinstance(row, TraceFolder)]
        picked = [
            row
            for row in self.rows
            if isinstance(row, WorkflowRunEvent)
            and any(passes((row, folder), statement) for folder in folders)
        ]
        self.written.append([row.event_id.int for row in picked])
        for row in picked:
            for column, value in statement._values.items():
                setattr(row, column.key, getattr(value, "value", None))
        return picked

    async def answer(self, request: httpx.Request) -> httpx.Response:
        """The service's side: note the event, wait if it is held, then answer."""
        assert self.open == 0, "a connection is held while the service works"
        body = json.loads(request.content)
        self.sent.append(body)
        self.headers.append(request.headers)
        await asyncio.sleep(0)  # A sender that never rests must not stop the test.
        if body["owner"] in self.held:
            await self.held[body["owner"]].wait()
        status = self.status.get(body["owner"], 200)
        if status is None:
            raise httpx.ConnectError("refused by 10.0.0.1", request=request)
        return httpx.Response(status, text="the service's own words")

    def ids(self) -> list[int]:
        """The number of each event sent, in order."""
        return [UUID(body["id"]).int for body in self.sent]

    async def wake(self, *, after: float = 0) -> None:
        """Move the clock, wake the sender, and wait until it has nothing to do."""
        self.now += timedelta(seconds=after)
        self.pass_ended.clear()
        worker_wakes.receive(None, 0, "", run_end_events.RUN_END_EVENTS_SUBJECT)
        async with asyncio.timeout(SOON):
            await self.pass_ended.wait()


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> World:
    """A world whose sender waits for wakes only, never for real time."""
    world = World()

    async def wait(changed: asyncio.Event, stop: asyncio.Event, delay: Any) -> None:
        """Note the wait asked for, and say when no call is open."""
        world.delays.append(delay)
        if not world.sender._sending:  # type: ignore[attr-defined]
            world.pass_ended.set()
        await wait_for_change(changed, stop, None)

    monkeypatch.setattr(run_end_events, "wait_for_change", wait)
    return world


@asynccontextmanager
async def _running(world: World, token: Any = None) -> AsyncIterator[None]:
    """The sender at work on *world*'s rows, stopped at the end."""
    send = RefinementSender(URL, token, httpx.MockTransport(world.answer))
    world.sender = RunEndEvents(  # type: ignore[attr-defined]
        world.session,  # type: ignore[arg-type]
        send,
        clock=lambda: world.now,
    )
    stop = asyncio.Event()
    task = asyncio.create_task(world.sender.run(stop))  # type: ignore[attr-defined]
    try:
        yield
    finally:
        stop.set()
        async with asyncio.timeout(SOON):
            await task


async def _until(holds: Any) -> None:
    """Let the other tasks run until *holds* is true."""
    async with asyncio.timeout(SOON):
        while not holds():
            await asyncio.sleep(0)


async def test_an_event_is_sent_whole_and_marked_delivered(world: World) -> None:
    """The service gets what its receiver reads, the run by its folder's name."""
    event = world.event(1)

    async def token() -> str:
        """Google's identity token."""
        return "id-token"

    async with _running(world, token):
        await _until(lambda: event.delivered_at)

    assert world.sent == [
        {
            "type": "workflow.run.ended",
            "version": 1,
            "id": str(event.event_id),
            "owner": "ann",
            "workflow": str(event.workflow_id),
            "lane": "mac",
            "run": "run-1",
            "run_id": str(event.run_id),
            "at": "2026-12-23T05:01:00+00:00",
            "started_at": "2026-12-23T04:31:00+00:00",
            "ended_at": "2026-12-23T05:00:00+00:00",
            "attempts": 1,
        }
    ]
    assert world.headers[0]["X-Serverless-Authorization"] == "Bearer id-token"
    assert (event.delivered_at, event.refused_at, event.attempts) == (NOW, None, 1)
    assert f"refinement:{event.workflow_id}" in world.notices
    assert (
        f"__live_refinement_cards__:{json.dumps(['ann', str(event.workflow_id)])}"
        in world.notices
    )


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (None, "no_answer"),
        (302, "error"),
        (401, "not_allowed"),
        (403, "not_allowed"),
        (404, "not_found"),
        (500, "error"),
        (503, "try_later"),
    ],
)
async def test_a_failed_event_is_sent_again_until_it_is_taken(
    world: World, status: int | None, error: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The same id each time, after 5 and then 10 seconds, with the history kept."""
    event = world.event(1)
    world.status["ann"] = status
    async with _running(world):
        await _until(lambda: event.attempts == 1)
        assert (event.last_error, event.delivered_at) == (error, None)
        assert event.next_attempt_at == NOW + timedelta(seconds=5)
        await world.wake(after=4)
        assert event.attempts == 1 and world.delays[-1] == 1
        await world.wake(after=1)
        assert event.attempts == 2
        assert event.next_attempt_at == world.now + timedelta(seconds=10)
        world.status["ann"] = 200
        await world.wake(after=10)

    assert world.ids() == [1, 1, 1]
    assert [body["attempts"] for body in world.sent] == [1, 2, 3]
    assert event.delivered_at == world.now and event.next_attempt_at is None
    assert "10.0.0.1" not in caplog.text and "own words" not in caplog.text


@pytest.mark.parametrize(
    ("status", "error"), [(409, "facts_changed"), (422, "not_understood")]
)
async def test_a_refused_event_is_never_sent_again_and_the_next_one_goes(
    world: World, status: int, error: str
) -> None:
    """A refusal is the service's last word on that event, not on the owner's others."""
    refused, following = world.event(1), world.event(2)
    world.status["ann"] = status
    async with _running(world):
        await _until(lambda: following.refused_at)
        await world.wake(after=3600)

    assert world.ids() == [1, 2]
    assert (refused.refused_at, refused.last_error) == (NOW, error)
    assert refused.delivered_at is None


async def test_one_owners_slow_answer_holds_up_only_their_own_events(
    world: World,
) -> None:
    """Bob's event arrives while Ann's call hangs; Ann's second waits for the first."""
    first, second = world.event(1), world.event(3)
    bobs = world.event(2, "bob")
    world.held["ann"] = asyncio.Event()
    async with _running(world):
        await _until(lambda: bobs.delivered_at)
        passes = len(world.delays)
        await _until(lambda: len(world.delays) > passes)
        assert sorted(world.ids()) == [1, 2] and first.attempts == 0
        world.held["ann"].set()
        await _until(lambda: second.delivered_at)
    assert [number for number in world.ids() if number != 2] == [1, 3]


async def test_one_owners_failure_leaves_the_others_events_due(world: World) -> None:
    """Bob's second event does not take on the wait of Ann's."""
    anns, second = world.event(3), world.event(2, "bob")
    world.event(1, "bob")
    world.status["ann"], world.held["bob"] = 503, asyncio.Event()
    async with _running(world):
        await _until(lambda: anns.attempts == 1)
        assert anns.next_attempt_at > NOW == second.next_attempt_at  # type: ignore[operator]
        world.held["bob"].set()
        await _until(lambda: second.delivered_at)


async def test_a_worker_that_stops_does_not_wait_for_a_slow_answer(
    world: World,
) -> None:
    """The event stays as it was, and the next worker sends it with the same id."""
    event = world.event(1)
    world.held["ann"] = asyncio.Event()
    async with _running(world):
        await _until(lambda: world.sent)
    assert (event.attempts, event.delivered_at) == (0, None)


async def test_a_new_event_sends_the_oldest_at_once_and_does_not_lengthen_the_wait(
    world: World,
) -> None:
    """After a long outage nothing sits behind an old event's wait."""
    oldest = world.event(1)
    world.status["ann"] = 503
    async with _running(world):
        await _until(lambda: oldest.attempts == 1)
        await world.wake(after=5)
        due = oldest.next_attempt_at
        newer = world.event(2)
        await world.wake()
        assert world.ids() == [1, 1, 1]
        assert oldest.next_attempt_at == newer.next_attempt_at == due
        await world.wake()
        assert world.ids() == [1, 1, 1]
        world.status["ann"] = 200
        world.event(3)
        await world.wake()
    assert world.ids() == [1, 1, 1, 1, 2, 3]


async def test_an_event_that_comes_during_a_failing_call_ends_the_wait(
    world: World,
) -> None:
    """The call was under way before it, so its failure says nothing about now."""
    oldest = world.event(1)
    world.status["ann"], world.held["ann"] = 503, asyncio.Event()
    async with _running(world):
        await _until(lambda: world.sent)
        world.event(2)
        world.held["ann"].set()
        await _until(lambda: oldest.attempts == 2)
        await world.wake()
    assert world.ids() == [1, 1]


async def test_an_older_event_stored_during_a_failing_call_is_tried_at_once(
    world: World,
) -> None:
    """Two commits can cross, so an event's own time doesn't say what a call knew of."""
    known = world.event(2)
    world.status["ann"], world.held["ann"] = 503, asyncio.Event()
    async with _running(world):
        await _until(lambda: world.sent)
        crossed = world.event(1)
        world.held["ann"].set()
        await _until(lambda: known.attempts == 1)
        await world.wake()
        assert world.ids() == [2, 1]
        # Its early try failed as well, so the wait stays what the first one made it.
        assert crossed.next_attempt_at == known.next_attempt_at
        assert known.next_attempt_at == NOW + timedelta(seconds=5)


async def test_a_new_worker_keeps_the_wait_an_early_try_finds(world: World) -> None:
    """The wait is in the row, so it outlives the worker that set it."""
    due = NOW + timedelta(hours=1)
    oldest, new = world.event(1, next_attempt_at=due, attempts=9), world.event(2)
    world.status["ann"] = 503
    async with _running(world):
        await _until(lambda: oldest.attempts == 10)
        await world.wake()
    assert world.ids() == [1]
    assert oldest.next_attempt_at == new.next_attempt_at == due


async def test_a_delivery_writes_no_other_event_whose_time_stays(world: World) -> None:
    """A long backlog costs one write for each delivery, and a pass one row."""
    events = [world.event(number) for number in range(1, 51)]
    async with _running(world):
        await _until(lambda: events[-1].delivered_at)
        await world.wake()
    everyone = list(range(1, 51))
    assert [ids for ids in world.written if ids] == [
        everyone,  # Marked as known before the first call.
        *([number] for number in everyone),
    ]
    assert max(world.read) == 1


async def test_an_answer_after_a_long_wait_frees_the_other_events_once(
    world: World,
) -> None:
    """They shared the wait, so the first delivery ends it for all of them."""
    events = [world.event(number) for number in range(1, 51)]
    world.status["ann"] = 503
    async with _running(world):
        await _until(lambda: events[0].attempts == 1)
        world.status["ann"] = 200
        world.written.clear()
        world.event(51)
        await world.wake()
    others = list(range(2, 51))
    assert [ids for ids in world.written if ids] == [
        [51],
        [1],
        others,
        *([number] for number in range(2, 52)),
    ]


async def test_an_event_deleted_during_its_call_is_let_go(world: World) -> None:
    """The workflow's delete wins, and the owner's next event still goes."""
    gone, following = world.event(1), world.event(2)
    world.held["ann"] = asyncio.Event()
    async with _running(world):
        await _until(lambda: world.sent)
        world.rows.remove(gone)
        world.held["ann"].set()
        await _until(lambda: following.delivered_at)
    assert world.ids() == [1, 2]


async def test_a_deleted_workflows_event_is_kept_and_not_sent(world: World) -> None:
    """Sent, it would have the service make rows again for data it is to remove."""
    event = world.event(1)
    folder = next(row for row in world.rows if isinstance(row, TraceFolder))
    folder.owner_id, folder.former_owner_id = None, "ann"
    assert await wake_due_run_end_events(world.session) == 0  # type: ignore[arg-type]
    async with _running(world):
        await world.wake()
    assert (world.ids(), event.attempts) == ([], 0)


async def test_a_service_that_never_answers_is_given_up_and_tried_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The limit is on the whole call, and the event stays."""
    monkeypatch.setattr(run_end_events, "ANSWER_SECONDS", 0.01)
    event = world.event(1)
    world.held["ann"] = asyncio.Event()
    async with _running(world):
        await _until(lambda: event.attempts == 1)
    assert (event.last_error, event.delivered_at) == ("no_answer", None)


async def test_no_google_token_is_no_call(world: World) -> None:
    """A call without the token would be refused by Google, which says less."""
    event = world.event(1)

    async def token() -> str:
        """Fail as google-auth does."""
        raise RuntimeError("account@project")

    async with _running(world, token):
        await _until(lambda: event.attempts == 1)
    assert world.sent == [] and event.last_error == "no_answer"


async def test_a_failed_read_is_tried_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A database error at the start loses no event and ends no consumer."""
    monkeypatch.setattr(run_end_events, "FIRST_BACKOFF_SECONDS", 0)
    event = world.event(1)
    read, failures = world.execute, [ConnectionError("gone")]

    async def execute(statement: Any) -> Any:
        """Fail once, then read."""
        if failures:
            raise failures.pop()
        return await read(statement)

    monkeypatch.setattr(world, "execute", execute)
    async with _running(world):
        await _until(lambda: event.delivered_at)


@pytest.mark.parametrize(
    ("more", "woken"),
    [
        ({}, 1),
        ({"next_attempt_at": NOW}, 1),
        ({"next_attempt_at": NOW + timedelta(seconds=1)}, 0),
        ({"delivered_at": NOW}, 0),
        ({"refused_at": NOW}, 0),
    ],
)
async def test_the_reconcile_wakes_only_for_an_event_that_is_due(
    world: World, more: dict[str, Any], woken: int
) -> None:
    """A lost wake is sent again; an event with a time ahead has its own."""
    world.event(1, **more)
    assert await wake_due_run_end_events(world.session) == woken  # type: ignore[arg-type]
    assert ("queue:run-end-events" in world.notices) == bool(woken)


def test_with_no_service_named_nothing_is_sent() -> None:
    """The events are kept until an address is set."""
    settings = ApiSettings(_env_file=None, refinement_service_url="")
    assert build_run_end_events(settings, None, None) is None  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("environment", "instance", "database", "sends"),
    [
        ("prod", "p:r:i", "ge", True),
        ("local", "p:r:i", "ge", False),
        ("local", "p:r:i", "ge_test_dev_ann", False),
        ("local", "", "ge", False),
        ("local", "", "ge_test_dev_ann", True),
    ],
)
async def test_a_local_worker_sends_only_from_a_database_of_its_own(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    environment: str,
    instance: str,
    database: str,
    sends: bool,
) -> None:
    """On production's database it neither takes an event nor wakes for one: the
    service it would tell is a local one."""
    api = ApiSettings(
        _env_file=None,
        refinement_service_url=URL,
        cloud_sql_instance=instance,
        database_url=f"postgresql+asyncpg://ge:ge@localhost:5432/{database}",
    )
    core = Settings(
        _env_file=None,
        data_dir=tmp_path,
        environment_name=environment,
        identity=IdentitySettings(backend=IdentityBackend.OIDC),
    )
    monkeypatch.setattr("ge_worker.service.get_api_settings", lambda: api)
    service = object.__new__(JobService)
    service._services = SimpleNamespace(settings=core)  # type: ignore[assignment]
    service._sessionmaker = world.session  # type: ignore[assignment]
    world.event(1)
    sender = build_run_end_events(api, core, world.session)  # type: ignore[arg-type]
    assert (sender is not None) == sends
    assert await service.wake_run_end_events() == int(sends)
    assert ("queue:run-end-events" in world.notices) == sends


class Google:
    """Google's side of an identity token, behind google-auth's own classes."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Answer for the worker's account and for its identity tokens."""
        from google.auth.transport import requests

        self.made = 0
        self.asked: list[tuple[str, dict[str, Any]]] = []
        self.answered = asyncio.Event()
        #: A second ask for a token is answered only after this.
        self.go_on = threading.Event()
        self._loop = asyncio.get_running_loop()
        monkeypatch.setattr(
            "ge_core.adapters.factory.gcp_worker_credentials", self.worker
        )
        monkeypatch.setattr(requests.AuthorizedSession, "post", self.post)

    async def worker(self, _settings: Any) -> Any:
        """The worker account, as `gcp_worker_credentials` impersonates it; a second
        one comes only once the first has its token."""
        from google.auth import credentials, impersonated_credentials

        class Source(credentials.Credentials):
            """The host's own identity, already valid."""

            token = "host"

            def refresh(self, request: Any) -> None:
                """Nothing to do."""

        self.made += 1
        await (asyncio.sleep(0) if self.made == 1 else self.answered.wait())
        return impersonated_credentials.Credentials(
            source_credentials=Source(),
            target_principal="worker@p.iam.gserviceaccount.com",
            target_scopes=[],
        )

    def post(self, url: str, **sent: Any) -> Any:
        """Google's answer to one ask for an identity token, in the refresh's thread."""
        self.asked.append((url, json.loads(sent["data"])))
        if len(self.asked) > 1:
            assert self.go_on.wait(SOON)
        self._loop.call_soon_threadsafe(self.answered.set)
        # A token that says only when it ends: header {}, payload {"exp": 4102444800}.
        return SimpleNamespace(status_code=200, json=lambda: {"token": ID_TOKEN})


async def test_the_token_is_the_batch_workers_and_names_its_email(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The service tells the worker from the API by the email in the token."""
    google = Google(monkeypatch)
    token = worker_identity(None, URL)

    assert await token() == await token() == ID_TOKEN
    ((url, body),) = google.asked
    assert "/worker@p.iam.gserviceaccount.com:generateIdToken" in url
    assert (body["audience"], body["includeEmail"]) == (URL, True)


async def test_two_owners_calls_at_a_cold_start_both_get_a_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second credential, made later, never takes the first one's place before it
    holds a token of its own."""
    google = Google(monkeypatch)
    token = worker_identity(None, URL)

    async with asyncio.timeout(SOON):
        calls = [asyncio.create_task(token()) for _ in range(2)]
        first = await calls[0]
        google.go_on.set()
        assert [first, await calls[1]] == [ID_TOKEN, ID_TOKEN]
    assert google.made == len(google.asked) == 1


async def test_a_deleting_lanes_run_end_event_is_held_until_removed(
    world: World,
) -> None:
    """Events for an open-removal lane wait while other lanes deliver, then send."""
    held = world.event(1)
    other = world.event(2)
    other_run = next(
        row
        for row in world.rows
        if isinstance(row, TraceRun) and row.run_id == other.run_id
    )
    other_run.lane = "linux"
    removal = DataRemoval(
        removal_id=UUID(int=91),
        scope="lane",
        owner_id="ann",
        workflow_id=held.workflow_id,
        lane="mac",
        remove_at=NOW,
        attempts=0,
        created_at=NOW,
    )
    world.rows.append(removal)
    async with _running(world):
        await _until(lambda: other.delivered_at)
        await world.wake()
        assert world.ids() == [2]
        assert held.delivered_at is None
        assert await wake_due_run_end_events(world.session) == 0  # type: ignore[arg-type]
        removal.removed_at = world.now
        removal.lane = None
        assert await wake_due_run_end_events(world.session) == 1  # type: ignore[arg-type]
        await world.wake()
        await _until(lambda: held.delivered_at)
    assert world.ids() == [2, 1]
