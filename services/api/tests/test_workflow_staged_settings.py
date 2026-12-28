"""Loop settings saved before the refinement service is there, and how they reach it."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from selected_reads_support import passes
from sqlalchemy.dialects.postgresql.dml import OnConflictDoUpdate
from test_refinement_presses import (
    ABOUT,
    COMMENT,
    EDIT,
    MARK,
    MASTER,
    MODELS,
    ONE,
    REFINE,
    SWITCH,
    Presses,
    _document,
)
from test_refinement_routes import (
    ADMIN,
    ADMINS_WORKFLOW,
    OWNER,
    SHAREE,
    STRANGER,
    UNAVAILABLE,
    WORKFLOW,
    Answer,
    _Google,
)
from test_refinement_routes import NOW as CLOCK

from ge_api import deps
from ge_api.db.tables import DataRemoval, WorkflowStagedSetting
from ge_api.routers import refinement
from ge_api.services import refinement_service, workflow_staged_settings
from ge_api.services.data_removals import LANE_DELETING
from ge_api.services.refinement_service import RefinementService
from ge_api.services.workflow_staged_settings import HANDING_OVER
from ge_api.settings import ApiSettings
from ge_core.ports.identity import Principal

NOW = datetime(2026, 12, 28, 12, tzinfo=UTC)
STAGED = f"{ONE}/staged-settings"
HANDOFF = f"{STAGED}/handoff"
SETTINGS = f"{ONE}/settings"
SWITCH_ON = (f"{ONE}/switch", {"lane": "mac", "on": True})
REASON = "a round runs on claude, codex, agy"
TABLE = WorkflowStagedSetting.__tablename__


def _staged(
    name: str, value: str, lane: str = "", workflow: UUID = WORKFLOW
) -> WorkflowStagedSetting:
    """One stored setting."""
    return WorkflowStagedSetting(
        workflow_id=workflow, lane=lane, name=name, value=value, saved_at=NOW
    )


class Connection:
    """One request's transaction over the stored rows: its changes land on commit, and
    a row it locked makes another request wait until then."""

    def __init__(self, world: Staging) -> None:
        """Nothing is locked or changed yet."""
        self.world, self.gone = world, list[Any]()
        self.changed: list[tuple[Any, dict[str, Any]]] = []
        #: A statement ran since the last commit, so a pooled connection is taken.
        self.open = False
        self.locked: set[str] = set()
        world.connections.append(self)

    async def _lock(self, statement: Any) -> None:
        """Take the lock a statement asks for, waiting for whoever has it."""
        self.open = True
        if isinstance(statement, sa.Delete | sa.Update):
            table = TABLE
        elif getattr(statement, "_for_update_arg", None) is None:
            return
        else:
            (table,) = (source.name for source in statement.get_final_froms())
        if table not in self.locked:
            await self.world.locks.setdefault(table, asyncio.Lock()).acquire()
            self.locked.add(table)

    async def scalar(self, statement: Any) -> Any:
        """The one row read, or None."""
        await self._lock(statement)
        return await self.world.store.scalar(statement)

    async def scalars(self, statement: Any) -> list[Any]:
        """The first value of each selected row."""
        await self._lock(statement)
        return await self.world.store.scalars(statement)

    async def execute(self, statement: Any) -> Any:
        """Store, change or delete a staged setting; the rest is read or noted."""
        await self._lock(statement)
        if isinstance(statement, sa.Delete | sa.Update):
            rows = [r for r in self.world.staged() if passes(r, statement, now=CLOCK)]
            if isinstance(statement, sa.Delete):
                self.gone += rows
            else:
                given: Any = statement._values
                values = {c.key: _value(v) for c, v in given.items()}
                self.changed += [(row, values) for row in rows]
            return None
        if isinstance(statement, sa.sql.dml.Insert):
            return self._upsert(statement)
        return await self.world.store.execute(statement)

    def _upsert(self, statement: Any) -> None:
        """Write over the row with the statement's conflict key, or add one."""
        values = {
            c.key: getattr(v, "value", None) for c, v in statement._values.items()
        }
        conflict = statement._post_values_clause
        assert isinstance(conflict, OnConflictDoUpdate)
        key = {column.name for column in WorkflowStagedSetting.__table__.primary_key}
        assert set(conflict.inferred_target_elements or ()) == key
        changed = dict(conflict.update_values_to_set)
        assert changed.pop("saved_at").name == "now"
        kept = {"reason": None, "claim_id": None, "claim_until": None}
        assert changed == {**kept, "value": changed["value"]}
        for row in self.world.staged():
            if all(getattr(row, name) == values[name] for name in key):
                row.value = changed["value"]
                return
        self.world.store.rows.append(WorkflowStagedSetting(**values, saved_at=NOW))

    async def commit(self) -> None:
        """Make the changes last and let the next request in."""
        await self.world.store.commit()
        for row, values in self.changed:
            for name, value in values.items():
                setattr(row, name, value)
        self.world.store.rows = [
            row for row in self.world.store.rows if row not in self.gone
        ]
        await self.rollback()

    async def rollback(self) -> None:
        """Forget what was not committed and let the next request in."""
        self.gone, self.changed, self.open = [], [], False
        for table in self.locked:
            self.world.locks[table].release()
        self.locked = set()


def _value(given: Any) -> Any:
    """What an UPDATE stores: a plain value, or a time from now."""
    if isinstance(given, sa.BinaryExpression):
        assert given.left.name == "now"
        return CLOCK + given.right.value
    return given.value


class Staging(Presses):
    """The app with stored settings, whose service refuses what a test says."""

    answer: Answer

    def __init__(self) -> None:
        """A service that takes every setting."""
        super().__init__()
        self.locks: dict[str, asyncio.Lock] = {}
        self.connections: list[Connection] = []
        #: The answer to one call, by the end of its path and the value it saves.
        self.refuses: dict[tuple[str, Any], httpx.Response] = {}
        #: How many database connections were taken while each call was open.
        self.held: list[int] = []
        self.answer = self._answer

    def _answer(self, request: httpx.Request) -> httpx.Response:
        """Refuse the call a test names, and answer any other as the service does."""
        self.held.append(sum(one.open for one in self.connections))
        _, name, body = _sent(request)
        refused = self.refuses.get((name, body and body.get("value")))
        return refused or _document(request)

    def off(self) -> None:
        """Serve a copy of the app with no service address."""
        self.settings.clear()

    def staged(self) -> list[WorkflowStagedSetting]:
        """Every stored setting."""
        return [r for r in self.store.rows if isinstance(r, WorkflowStagedSetting)]

    def left(self) -> list[tuple[str, str, str]]:
        """The lane, name and value of each one."""
        return sorted((row.lane, row.name, row.value) for row in self.staged())

    def sent(self) -> list[tuple[str, str, Any]]:
        """The method, last part of the path and body of each call to the service."""
        return [_sent(call) for call in self.calls]

    async def _session(self) -> AsyncIterator[Connection]:
        """`get_session`: commits what went well and rolls back what did not."""
        connection = Connection(self)
        try:
            yield connection
            await connection.commit()
        except Exception:
            await connection.rollback()
            raise

    async def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        who: Principal = OWNER,
        **headers: str,
    ) -> httpx.Response:
        """What one person's browser gets."""
        settings = ApiSettings(**{"_env_file": None, **self.settings})
        app = FastAPI()
        app.include_router(refinement.router)
        app.include_router(refinement.app_owned_router)
        app.state.api_settings = settings
        app.state.services = self.services
        app.state.refinement_service = RefinementService(
            settings, httpx.MockTransport(self._service)
        )
        app.dependency_overrides[deps.get_current_user] = lambda: who
        app.dependency_overrides[deps.get_session] = self._session
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return await client.request(method, path, json=body, headers=headers)


def _sent(request: httpx.Request) -> tuple[str, str, Any]:
    """A call's method, the last part of its path, and its body."""
    body = json.loads(request.content) if request.content else None
    return request.method, request.url.path.rsplit("/", 1)[1], body


def _refusal(status: int = 422, summary: str = REASON) -> httpx.Response:
    """The service's no to a value, with the sentence a page shows."""
    return httpx.Response(status, json={"error": "bad_value", "summary": summary})


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Staging:
    """An app, a service and Google, all answering."""
    monkeypatch.setattr(refinement_service, "CloudRunIdentityTokenProvider", _Google)
    return Staging()


async def test_a_press_first_hands_over_staged_settings_in_order(
    world: Staging,
) -> None:
    """The service notes the CLI in force with a model, so a lane's before its
    workflow's, or a model before its CLI, would be saved for the wrong one."""
    world.store.rows += [
        _staged("model", "gpt-6.2-sol", "mac"),
        _staged("cli", "codex", "mac"),
        _staged("wrong", "It stopped", "mac"),
        _staged("effort", "high"),
        _staged("model", "gemini-4-neon"),
        _staged("cli", "agy"),
        _staged("notes", "Be brief"),
        _staged("brief", "Another's", workflow=ADMINS_WORKFLOW),
    ]
    answer = await world.call("POST", *SWITCH_ON)
    assert answer.status_code == 200
    assert world.sent() == [
        ("POST", "notes", {"value": "Be brief"}),
        ("POST", "cli", {"value": "agy"}),
        ("POST", "model", {"value": "gemini-4-neon"}),
        ("POST", "effort", {"value": "high"}),
        ("POST", "wrong", {"value": "It stopped", "lane": "mac"}),
        ("POST", "cli", {"value": "codex", "lane": "mac"}),
        ("POST", "model", {"value": "gpt-6.2-sol", "lane": "mac"}),
        ("POST", "switch", {"lane": "mac", "on": True}),
    ]
    assert [row.workflow_id for row in world.staged()] == [ADMINS_WORKFLOW]
    # A slow service must not hold one of the app's few database connections.
    assert world.held == [0] * 8


async def test_a_settings_read_sends_nothing_and_shows_its_owner_what_is_left(
    world: Staging,
) -> None:
    """Another site can make the owner's browser send a GET, so it must start nothing.
    A brief is the owner's own words, so nobody it is shared with sees it."""
    world.store.rows += [
        _staged("brief", "Mine", "mac"),
        _staged("master_start", "auto"),
        _staged("brief", "Another's", workflow=ADMINS_WORKFLOW),
    ]
    mine = await world.call("GET", SETTINGS)
    theirs = await world.call("GET", SETTINGS, who=SHAREE)
    assert (mine.status_code, theirs.status_code) == (200, 200)
    assert world.sent() == [("GET", "settings", None)] * 2
    assert mine.json()["staged_left"] == [
        {"lane": "", "name": "master_start", "value": "auto", "reason": None},
        {"lane": "mac", "name": "brief", "value": "Mine", "reason": None},
    ]
    assert "staged_left" not in theirs.json()
    assert (len(world.staged()), world.held) == (3, [0, 0])


async def test_the_owners_page_hands_over_what_is_staged(world: Staging) -> None:
    """Its other tabs, and the rounds the service names, hear of it."""
    world.store.rows.append(_staged("linear", "STA-1"))
    answer = await world.call("POST", HANDOFF)
    assert (answer.status_code, answer.json()) == (200, {"staged_left": []})
    assert world.sent() == [("POST", "linear", {"value": "STA-1"})]
    assert world.staged() == []
    assert any(f"notify {ABOUT} {ABOUT}:run-1" in line for line in world.store.log)


@pytest.mark.parametrize(
    ("who", "headers", "status"),
    [
        (OWNER, {"authorization": "Bearer se_key_secret"}, 403),
        (SHAREE, {}, 404),
        (STRANGER, {}, 404),
        (ADMIN, {}, 404),
    ],
    ids=["api key", "sharee", "stranger", "admin"],
)
async def test_only_the_owners_browser_hands_over(
    world: Staging, who: Principal, headers: dict[str, str], status: int
) -> None:
    """A handoff presses the settings' buttons, which no one else and no key may."""
    world.store.rows.append(_staged("master_start", "auto"))
    answer = await world.call("POST", HANDOFF, who=who, **headers)
    assert (answer.status_code, world.sent()) == (status, [])
    assert world.left() == [("", "master_start", "auto")]


@pytest.mark.parametrize("status", [404, 409, 422])
async def test_a_refused_value_stays_with_its_reason(
    world: Staging, status: int
) -> None:
    """The rest still goes, and a page opened later still shows what was wrong."""
    said = {404: "The service has no such setting."}.get(status, REASON)
    refusal = (
        httpx.Response(404, json={"error": "not_found"})
        if status == 404
        else _refusal(status)
    )
    world.refuses["linear", "?"] = refusal
    world.store.rows += [_staged("linear", "?", "mac"), _staged("notes", "Be brief")]
    for method, path in (("POST", HANDOFF), ("GET", SETTINGS)):
        answer = await world.call(method, path)
        assert (answer.status_code, answer.json()["staged_left"]) == (
            200,
            [{"lane": "mac", "name": "linear", "value": "?", "reason": said}],
        )
    assert world.left() == [("mac", "linear", "?")]


async def test_a_model_waits_for_a_refused_cli(world: Staging) -> None:
    """Sent alone it would be saved for the default CLI. An effort is no such reason."""
    world.refuses["cli", "gone"] = _refusal()
    world.store.rows += [
        _staged("cli", "gone"),
        _staged("model", "m"),
        _staged("effort", "high", "mac"),
        _staged("notes", "Be brief", "mac"),
    ]
    answer = await world.call("POST", HANDOFF)
    assert [name for _, name, _ in world.sent()] == ["cli", "notes"]
    assert [
        (one["lane"], one["name"], one["reason"])
        for one in answer.json()["staged_left"]
    ] == [("", "cli", REASON), ("", "model", None), ("mac", "effort", None)]

    world.store.rows = [r for r in world.store.rows if r not in world.staged()]
    world.store.rows += [_staged("effort", "odd"), _staged("cli", "codex", "mac")]
    world.refuses["effort", "odd"] = _refusal()
    await world.call("POST", HANDOFF)
    assert world.left() == [("", "effort", "odd")]


async def test_a_refused_lane_holds_back_no_other_lane(world: Staging) -> None:
    """A lane runs on its own CLI or the workflow's, never on another lane's."""
    world.refuses["cli", "gone"] = _refusal()
    world.store.rows += [
        _staged("cli", "gone", "linux"),
        _staged("model", "m", "linux"),
        _staged("cli", "codex", "mac"),
        _staged("model", "gpt-6.2-sol", "mac"),
    ]
    await world.call("POST", HANDOFF)
    assert world.left() == [("linux", "cli", "gone"), ("linux", "model", "m")]


async def test_no_answer_keeps_what_the_service_has_not_taken(world: Staging) -> None:
    """The press is not sent. What was taken is not sent again, and the open pages hear
    of it. The rest is free at once for the next press."""
    world.refuses["wrong", "?"] = _refusal()
    world.refuses["model", "m"] = httpx.Response(500)
    world.store.rows += [
        _staged("wrong", "?"),
        _staged("cli", "codex"),
        _staged("model", "m"),
        _staged("effort", "high"),
    ]
    for path, body, sent in (
        (*SWITCH_ON, ["wrong", "cli", "model"]),
        (HANDOFF, None, ["wrong", "model"]),
    ):
        world.calls.clear()
        world.store.log.clear()
        answer = await world.call("POST", path, body)
        assert (answer.status_code, answer.json()) == (503, {"detail": UNAVAILABLE})
        assert [name for _, name, _ in world.sent()] == sent
        assert [(row.name, row.reason) for row in world.staged()] == [
            ("wrong", REASON),
            ("model", None),
            ("effort", None),
        ]
        assert sum(line.startswith("notify") for line in world.store.log) == 1


async def test_a_handoff_starts_no_call_that_could_outlast_its_claim(
    world: Staging, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The service may take 5 minutes for one. Another handoff could then run beside it,
    and the older value land last."""
    clock = [0.0]
    monkeypatch.setattr(workflow_staged_settings, "monotonic", lambda: clock[0])

    def slow(request: httpx.Request) -> httpx.Response:
        """Answer the first in time, and the second with 5 minutes of the claim left."""
        clock[0] += 239 if clock[0] == 0 else 61
        return _document(request)

    world.answer = slow
    world.store.rows += [_staged(name, "x") for name in ("brief", "notes", "wrong")]
    answer = await world.call("POST", HANDOFF)
    assert (answer.status_code, answer.json()) == (503, {"detail": UNAVAILABLE})
    assert [name for _, name, _ in world.sent()] == ["brief", "notes"]
    assert world.left() == [("", "wrong", "x")]


async def test_the_owners_save_has_a_claim_of_its_own_length(world: Staging) -> None:
    """The handoff before it may have used up most of the first one."""
    row = _staged("model", "old")
    until: list[datetime | None] = []

    def answer(request: httpx.Request) -> httpx.Response:
        """Refuse the old value as its claim runs out, and take the new one."""
        if _sent(request)[2] == {"value": "old"}:
            row.claim_until = CLOCK + timedelta(seconds=1)
            return _refusal()
        until.append(row.claim_until)
        return _document(request)

    world.answer = answer
    world.store.rows.append(row)
    saved = await world.call("POST", f"{SETTINGS}/model", {"value": "new"})
    assert (saved.status_code, world.left()) == (200, [])
    assert until == [CLOCK + timedelta(minutes=10)]


async def test_a_handoff_that_died_holds_its_rows_no_longer_than_its_claim(
    world: Staging,
) -> None:
    """A deploy can end the process that had them."""
    row = _staged("model", "m")
    row.claim_id = UUID(int=5)
    world.store.rows.append(row)
    for until, status in ((timedelta(seconds=1), 409), (timedelta(0), 200)):
        row.claim_until = CLOCK + until
        assert (await world.call("POST", HANDOFF)).status_code == status
    assert (len(world.sent()), world.staged()) == (1, [])


async def test_a_late_handoff_leaves_what_another_has_claimed(world: Staging) -> None:
    """Its claim ran out during a call, so the row is no longer its own to delete."""
    row = _staged("model", "m")

    def late(request: httpx.Request) -> httpx.Response:
        """Another handoff claims the row while this one's call is open."""
        row.claim_id = UUID(int=5)
        return _document(request)

    world.answer = late
    world.store.rows.append(row)
    assert (await world.call("POST", HANDOFF)).status_code == 200
    assert (world.left(), row.claim_id) == ([("", "model", "m")], UUID(int=5))


@pytest.mark.parametrize("press", [SWITCH_ON, REFINE, MASTER], ids=["on", "run", "all"])
async def test_no_round_starts_without_a_refused_setting(
    world: Staging, press: tuple[str, Any]
) -> None:
    """It would run, and be paid for, on settings the owner did not choose."""
    world.refuses["cli", "gone"] = _refusal()
    world.store.rows.append(_staged("cli", "gone"))
    answer = await world.call("POST", *press)
    assert (answer.status_code, answer.json()) == (422, {"detail": REASON})
    assert [name for _, name, _ in world.sent()] == ["cli"]


@pytest.mark.parametrize(
    "press",
    [SWITCH, MARK, MODELS, EDIT, COMMENT],
    ids=["off", "mark", "models", "plan", "comment"],
)
async def test_a_press_that_starts_no_work_hands_nothing_over(
    world: Staging, press: tuple[str, Any]
) -> None:
    """Turning a lane off must not wait for a staged setting the service cannot take."""
    world.refuses["model", "m"] = httpx.Response(500)
    world.store.rows.append(_staged("model", "m"))
    answer = await world.call("POST", *press)
    assert answer.status_code == 200
    assert [name for _, name, _ in world.sent()] == [press[0].rsplit("/", 1)[1]]
    assert (world.held, world.left()) == ([0], [("", "model", "m")])


async def test_the_owners_own_save_replaces_a_refused_one(world: Staging) -> None:
    """Else the old value could land over the new one, should the service take it later.
    A lane's save is not the workflow's, and one that is refused replaces nothing."""
    world.refuses["group", "gone"] = _refusal()
    world.store.rows.append(_staged("group", "gone"))
    lane = await world.call("POST", f"{SETTINGS}/group", {"value": "on", "lane": "mac"})
    assert (lane.status_code, world.left()) == (200, [("", "group", "gone")])
    refused = await world.call("POST", f"{SETTINGS}/group", {"value": "gone"})
    assert (refused.status_code, world.left()) == (422, [("", "group", "gone")])
    saved = await world.call("POST", f"{SETTINGS}/group", {"value": "on"})
    assert (saved.status_code, world.left()) == (200, [])

    world.refuses["cli", "gone"] = _refusal()
    world.store.rows += [_staged("cli", "gone"), _staged("cli", "gone", "mac")]
    lane = await world.call(
        "POST", f"{SETTINGS}/cli", {"value": "codex", "lane": "mac"}
    )
    assert (lane.status_code, world.left()) == (200, [("", "cli", "gone")])


async def test_a_refused_value_never_lands_over_the_owners_newer_one(
    world: Staging,
) -> None:
    """Another tab hands over while the save is open, and by then the service would
    take the old value."""
    saving, go = asyncio.Event(), asyncio.Event()
    world.refuses["model", "old"] = _refusal()

    async def slow(request: httpx.Request) -> httpx.Response:
        """Hold the owner's save back until the test lets it go."""
        if _sent(request)[2] == {"value": "new"}:
            saving.set()
            await go.wait()
        return world._answer(request)

    world.answer = slow
    world.store.rows.append(_staged("model", "old"))
    async with asyncio.timeout(5), asyncio.TaskGroup() as both:
        save = both.create_task(
            world.call("POST", f"{SETTINGS}/model", {"value": "new"})
        )
        await saving.wait()
        world.refuses.clear()
        assert (await world.call("POST", HANDOFF)).status_code == 409
        go.set()
    assert save.result().status_code == 200
    assert world.held == [0, 0]
    values = [body["value"] for _, name, body in world.sent() if name == "model"]
    assert (values, world.left()) == (["old", "new"], [])


async def test_a_save_with_no_answer_forgets_the_old_value(world: Staging) -> None:
    """It may have landed, and the old value must not be sent over it later."""
    world.refuses["model", "old"] = _refusal()
    world.refuses["model", "new"] = httpx.Response(500)
    world.store.rows.append(_staged("model", "old"))
    answer = await world.call("POST", f"{SETTINGS}/model", {"value": "new"})
    assert (answer.status_code, world.left()) == (503, [])


async def test_a_handoff_has_its_settings_to_itself(world: Staging) -> None:
    """Else its older value could land after the press that replaced it, or a round run
    without it. Turning a lane off is answered at once all the same."""
    first, go = asyncio.Event(), asyncio.Event()

    async def slow(request: httpx.Request) -> httpx.Response:
        """Hold the staged value back until the test lets it go."""
        if _sent(request)[2] == {"value": "old"}:
            first.set()
            await go.wait()
        return _document(request)

    world.answer = slow
    world.store.rows.append(_staged("model", "old"))
    save = ("POST", f"{SETTINGS}/model", {"value": "new"})
    async with asyncio.timeout(5), asyncio.TaskGroup() as both:
        handoff = both.create_task(world.call("POST", HANDOFF))
        await first.wait()
        for method, path, body in (
            save,
            ("POST", *SWITCH_ON),
            ("POST", HANDOFF, None),
            ("PUT", f"{STAGED}/model", {"value": ""}),
        ):
            answer = await world.call(method, path, body)
            assert (answer.status_code, answer.json()) == (
                409,
                {"detail": HANDING_OVER},
            )
        assert (await world.call("PUT", f"{STAGED}/brief", {"value": ""})).is_success
        assert (await world.call("POST", *SWITCH)).status_code == 200
        go.set()
    assert (handoff.result().status_code, world.left()) == (200, [])
    assert (await world.call(*save)).status_code == 200
    values = [body["value"] for _, name, body in world.sent() if name == "model"]
    assert values == ["old", "new"]


async def test_settings_are_staged_replaced_and_cleared(world: Staging) -> None:
    """A lane's page also reads the workflow's own, and no other lane's."""
    world.off()
    for name, body in (
        ("brief", {"value": "Look at 'handoffs'; then stop"}),
        ("planners", {"value": 2}),
        ("brief", {"value": "Shorter", "lane": "  mac "}),
        ("brief", {"value": "Theirs", "lane": "linux"}),
        ("brief", {"value": "Longer"}),
    ):
        saved = await world.call("PUT", f"{STAGED}/{name}", body)
        assert saved.status_code == 200, saved.text
    read = await world.call("GET", f"{STAGED}?lane=mac")
    assert [
        (one["lane"], one["name"], one["value"]) for one in read.json()["settings"]
    ] == [("", "brief", "Longer"), ("", "planners", "2"), ("mac", "brief", "Shorter")]
    assert read.json()["settings"][0]["saved_at"] == "2026-12-28T12:00:00Z"

    for value, lane in (("", None), (None, "mac")):
        clear = {"value": value, "lane": lane}
        cleared = await world.call("PUT", f"{STAGED}/brief", clear)
        assert cleared.status_code == 200
    assert world.left() == [("", "planners", "2"), ("linux", "brief", "Theirs")]
    assert (await world.call("PUT", f"{STAGED}/planners", {"value": " \n"})).is_success
    assert world.left() == [("linux", "brief", "Theirs")]
    assert world.calls == []
    assert sum(f"notify {ABOUT} " in line for line in world.store.log) == 8


async def test_all_lanes_reads_every_staged_setting_and_rejects_lane_combination(
    world: Staging,
) -> None:
    """Level 2 reads every lane's staged grouping in one call, refusing both filters."""
    world.off()
    world.store.rows += [
        _staged("group", "off"),
        _staged("group", "on", "mac"),
        _staged("group", "review", "linux"),
    ]
    read = await world.call("GET", f"{STAGED}?all_lanes=true")
    assert read.status_code == 200
    assert [
        (one["lane"], one["name"], one["value"]) for one in read.json()["settings"]
    ] == [("", "group", "off"), ("linux", "group", "review"), ("mac", "group", "on")]
    both = await world.call("GET", f"{STAGED}?all_lanes=true&lane=mac")
    assert both.status_code == 422
    denied = await world.call("GET", f"{STAGED}?all_lanes=true", who=SHAREE)
    assert denied.status_code == 404


@pytest.mark.parametrize(
    "who", [SHAREE, STRANGER, ADMIN], ids=["sharee", "stranger", "admin"]
)
async def test_only_the_owner_reads_or_stages_settings(
    world: Staging, who: Principal
) -> None:
    """A brief is the owner's own words, also where the workflow is shared."""
    world.off()
    world.store.rows.append(_staged("brief", "Private"))
    read = await world.call("GET", STAGED, who=who)
    write = await world.call("PUT", f"{STAGED}/brief", {"value": "x"}, who)
    assert (read.status_code, write.status_code) == (404, 404)
    assert world.left() == [("", "brief", "Private")]


async def test_a_staged_save_is_refused_as_a_press_is(world: Staging) -> None:
    """By API key, for a lane being deleted, and for text Postgres cannot hold."""
    world.off()
    path, body = f"{STAGED}/brief", {"value": "x", "lane": "mac"}
    keyed = await world.call("PUT", path, body, Authorization="Bearer se_workflow.key")
    assert keyed.status_code == 403
    for bad in ({"value": "a\x00"}, {"value": "x", "lane": "a/b"}, {"value": True}):
        assert (await world.call("PUT", path, bad)).status_code == 422
    world.store.rows.append(
        DataRemoval(
            removal_id=UUID(int=99),
            scope="lane",
            owner_id=OWNER.user_id,
            workflow_id=WORKFLOW,
            lane="mac",
            remove_at=NOW,
            attempts=0,
            created_at=NOW,
        )
    )
    deleting = await world.call("PUT", path, body)
    assert (deleting.status_code, deleting.json()) == (409, {"detail": LANE_DELETING})
    assert world.staged() == []


async def test_nothing_new_is_staged_while_the_service_is_there(
    world: Staging,
) -> None:
    """Two places to save would disagree. A leftover can still be cleared, or one that
    the service never takes would hold every round back for good."""
    world.store.rows.append(_staged("database_env", "DSN"))
    refused = await world.call("PUT", f"{STAGED}/brief", {"value": "x"})
    assert (refused.status_code, refused.json()) == (
        409,
        {"detail": "Refinement is on. Save this in its settings."},
    )
    assert world.left() == [("", "database_env", "DSN")]
    cleared = await world.call("PUT", f"{STAGED}/database_env", {"value": ""})
    assert (cleared.json(), world.staged()) == ({"settings": []}, [])
