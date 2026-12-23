"""A workflow's event log: the app's events in the app's order, what the refinement
service says came of each, and what is shown when it can't say."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
import pytest
from test_refinement_routes import (
    ADMIN,
    ADMINS_WORKFLOW,
    NOW,
    OWNER,
    SHAREE,
    STRANGER,
    UNAVAILABLE,
    WORKFLOW,
    Answer,
    World,
    _claim,
    _Google,
)

from ge_api.db.tables import TraceRun, WorkflowRunEvent
from ge_api.services import refinement_service
from ge_core.ports.identity import Principal

LOG = f"/refinement/workflows/{WORKFLOW}/events"
NO_SUCH_PAGE = "This page of events can't be opened. Go back to the newest events."
REFUSED = "Refinement refused this end event."
DOWN = httpx.Response(503, json={"error": "unavailable"})


class Service:
    """The service's event search by its contract: newest first by time and id, `before`
    an event it knows, `from` on and `to` not, and never more than `limit`."""

    def __init__(self) -> None:
        """Know of no event yet."""
        self.records: list[dict[str, Any]] = []
        self.asked: list[httpx.QueryParams] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """One page of the records the query picks."""
        asked = request.url.params
        self.asked.append(asked)
        found = sorted(self.records, key=_place, reverse=True)
        if ids := asked.get_list("ids"):
            found = [one for one in found if one["id"] in ids]
        if "outcome" in asked:
            found = [one for one in found if one["outcome"] == asked["outcome"]]
        if "from" in asked:
            since = datetime.fromisoformat(asked["from"])
            found = [one for one in found if _place(one)[0] >= since]
        if "to" in asked:
            until = datetime.fromisoformat(asked["to"])
            found = [one for one in found if _place(one)[0] < until]
        if "before" in asked:
            known = {one["id"]: _place(one) for one in self.records}
            if asked["before"] not in known:
                return httpx.Response(422, json={"error": "bad_request"})
            found = [one for one in found if _place(one) < known[asked["before"]]]
        most = int(asked.get("limit", len(ids) or 50))
        return httpx.Response(200, json={"format": 1, "events": found[:most]})


def _place(record: dict[str, Any]) -> tuple[datetime, str]:
    """Where the service lists a record."""
    return datetime.fromisoformat(record["at"]), record["id"]


class Log(World):
    """The app over stored events, and a service that knows of some of them."""

    def __init__(self) -> None:
        """A shared workflow with no event yet."""
        super().__init__()
        self.service = Service()
        self.answer: Answer = self.service

    def event(
        self,
        number: int,
        *,
        at: datetime | None = None,
        lane: str = "mac",
        name: str | None = None,
        workflow: UUID = WORKFLOW,
        led_to: str | None = None,
        **more: Any,
    ) -> None:
        """Event *number*, *number* minutes before NOW unless *at* says when, delivered
        unless *more* says otherwise; the service knows it if it *led_to* something."""
        at = at or NOW - timedelta(minutes=number)
        run = TraceRun(
            run_id=UUID(int=9000 + number),
            workflow_id=workflow,
            lane=lane,
            name=name or f"Run {number}",
            folder=f"run-{number}",
        )
        kept = {"attempts": 1, "delivered_at": at, "ended_at": at} | more
        event = WorkflowRunEvent(
            event_id=UUID(int=number),
            workflow_id=workflow,
            run_id=run.run_id,
            at=at,
            se_key_prefix="se_private",
            **kept,
        )
        self.store.rows += [run, event]
        if led_to:
            self.service.records.append(
                {
                    "id": str(event.event_id),
                    "at": at.isoformat(),
                    "lane": lane,
                    "run": run.folder,
                    "outcome": led_to,
                    "summary": f"{led_to}, says the service.",
                    "last_error": None,
                }
            )

    async def page(self, who: Principal = OWNER, **asked: Any) -> dict[str, Any]:
        """One page of the log as *who* reads it."""
        answer = await self.get(who, LOG, params=asked)
        assert answer.status_code == 200, answer.text
        page: dict[str, Any] = answer.json()
        return page

    async def numbers(self, **asked: Any) -> list[int]:
        """The number of each event on every page of a search, in order."""
        found: list[int] = []
        while True:
            page = await self.page(**asked)
            found += _numbers(page)
            if page["next"] is None:
                return found
            assert page["next"] == page["events"][-1]["id"]
            asked["before"] = page["next"]


def _numbers(page: dict[str, Any]) -> list[int]:
    """The number of each event on a page."""
    return [UUID(event["id"]).int for event in page["events"]]


#: What the app keeps of an event the service has not taken, or never will.
NEW: dict[str, Any] = {"attempts": 0, "delivered_at": None}
FAILING = NEW | {"attempts": 4, "last_error": "no_answer", "next_attempt_at": NOW}
FINAL = NEW | {"attempts": 1, "last_error": "facts_changed", "refused_at": NOW}


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> Log:
    """An app, a service and Google, all answering."""
    monkeypatch.setattr(refinement_service, "CloudRunIdentityTokenProvider", _Google)
    return Log()


async def test_each_event_shows_once_with_the_result_of_its_own_id(log: Log) -> None:
    """Break: records joined by their place or by the run's name, an event the service
    has no record of left out, or the browser's own query passed on."""
    log.event(1, name="Same name")
    log.event(2, name="Same name", lane="linux", led_to="workflow_off")
    log.event(3, led_to="started")
    log.service.records[1]["round"] = "round-7"
    page = await log.page(path="/v1/admin")
    assert [
        (UUID(e["id"]).int, e["kind"], e["run"]["lane"], e["run"]["name"], e["result"])
        for e in page["events"]
    ] == [
        (1, "event", "mac", "Same name", None),
        (
            2,
            "event",
            "linux",
            "Same name",
            {
                "outcome": "workflow_off",
                "summary": "workflow_off, says the service.",
                "round": None,
            },
        ),
        (
            3,
            "event",
            "mac",
            "Run 3",
            {
                "outcome": "started",
                "summary": "started, says the service.",
                "round": "round-7",
            },
        ),
    ]
    assert (page["results"], page["next"]) == ("ok", None)
    (asked,) = log.service.asked
    assert log.calls[0].url.path == f"/v1/workflows/{WORKFLOW}/events"
    assert sorted(set(asked)) == ["ids", "limit"]
    assert asked.get_list("ids") == [str(UUID(int=n)) for n in (1, 2, 3)]


async def test_the_log_is_sorted_by_when_the_event_came(log: Log) -> None:
    """Break: sorted by the run's end, which can be long before its event."""
    log.event(1, ended_at=NOW - timedelta(days=9))
    log.event(2)
    assert await log.numbers() == [1, 2]


@pytest.mark.parametrize("outcome", [None, "workflow_off"])
async def test_events_of_one_moment_are_each_on_one_page(
    log: Log, outcome: str | None
) -> None:
    """Break: a cursor by time alone, which skips or repeats at a page's edge, or an
    edge that the service is asked past by time alone."""
    for number in range(1, 121):
        log.event(number, at=NOW, led_to="workflow_off")
    asked = {"outcome": outcome} if outcome else {}
    assert await log.numbers(**asked) == list(range(120, 0, -1))


@pytest.mark.parametrize(("events", "more"), [(50, False), (51, True)])
async def test_there_is_a_next_page_only_when_it_has_an_event(
    log: Log, events: int, more: bool
) -> None:
    """Break: a last page that is empty, or an event no page has."""
    for number in range(1, events + 1):
        log.event(number)
    page = await log.page()
    assert _numbers(page) == list(range(1, 51))
    assert page["next"] == (str(UUID(int=50)) if more else None)


@pytest.mark.parametrize(
    ("kept", "delivery"),
    [
        (NEW, ("waiting", 0, None, None)),
        (FAILING, ("retrying", 4, None, "Refinement did not answer.")),
        (
            FAILING | {"last_error": "not_allowed"},
            ("retrying", 4, None, "Refinement answered with an error."),
        ),
        ({}, ("delivered", 1, "2026-12-21T23:59:00Z", None)),
        (FINAL, ("refused", 1, None, REFUSED)),
        (FINAL | {"last_error": "not_understood"}, ("refused", 1, None, REFUSED)),
    ],
    ids=["new", "no answer", "an error", "delivered", "other facts", "not understood"],
)
async def test_a_row_says_how_its_delivery_stands(
    log: Log, kept: dict[str, Any], delivery: tuple[Any, ...]
) -> None:
    """Break: one state taken for another, or the stored code, key prefix or owner given
    out with the row."""
    log.event(1, **kept)
    answer = await log.get(SHAREE, LOG)
    (event,) = answer.json()["events"]
    names = ("state", "attempts", "delivered_at", "problem")
    assert tuple(event["delivery"][name] for name in names) == delivery
    due = "2026-12-22T00:00:00Z" if delivery[0] == "retrying" else None
    assert event["delivery"]["next_attempt_at"] == due
    for private in ("se_private", OWNER.user_id, kept.get("last_error") or "se_"):
        assert private not in answer.text


async def test_a_refused_event_is_never_given_another_events_result(log: Log) -> None:
    """Break: the record the service holds under a refused event's id, which has other
    facts (its 409), shown or found as what came of this one."""
    log.event(1, **FINAL, led_to="started")
    log.event(2, led_to="started")
    log.event(3, **FINAL, led_to="refused")
    first, second, _third = (await log.page())["events"]
    assert (first["delivery"]["state"], first["result"]) == ("refused", None)
    assert second["result"]["outcome"] == "started"
    assert await log.numbers(outcome="started") == [2]
    # This search has the service's own refused records at hand, event 3's among them.
    refused = (await log.page(outcome="refused"))["events"]
    assert [(UUID(e["id"]).int, e["result"]) for e in refused] == [(1, None), (3, None)]


@pytest.mark.parametrize(
    "answer",
    [
        DOWN,
        httpx.Response(422, json={"error": "bad_request"}),
        httpx.Response(200, json={"format": 1}),
        httpx.Response(200, json={"events": [{"id": "private words"}]}),
    ],
    ids=["down", "refuses the ids", "no list", "no record"],
)
async def test_without_the_service_the_rows_are_there_and_say_so(
    log: Log, caplog: pytest.LogCaptureFixture, answer: httpx.Response
) -> None:
    """Break: the failure read as "no record", the list emptied, the page failed, or
    the service's own text in the log."""
    log.event(1, led_to="started")
    log.event(2, **FAILING)
    log.answer = lambda _request: answer
    page = await log.page()
    assert (_numbers(page), page["results"]) == ([1, 2], "unavailable")
    assert [event["result"] for event in page["events"]] == [None, None]
    assert page["events"][1]["delivery"]["state"] == "retrying"
    assert "owner=owner" in caplog.text and "private words" not in caplog.text


@pytest.mark.parametrize("outcome", ["started", "refused"])
async def test_a_search_by_what_only_the_service_knows_fails_without_it(
    log: Log, outcome: str
) -> None:
    """Break: an empty or half list that reads as "there are no such events"."""
    log.event(1, **FINAL)
    log.answer = lambda _request: DOWN
    answer = await log.get(OWNER, LOG, params={"outcome": outcome})
    assert (answer.status_code, answer.json()) == (503, {"detail": UNAVAILABLE})


async def test_undelivered_events_are_found_without_the_service(log: Log) -> None:
    """Break: the service asked for an outcome that only the app has, or an event that
    was taken or finally refused found as not delivered."""
    log.event(1, **NEW)
    log.event(2)
    log.event(3, **FAILING, led_to="waiting")  # Its answer was lost.
    log.event(4, **FINAL)
    log.answer = lambda _request: DOWN
    page = await log.page(outcome="not_delivered")
    assert (_numbers(page), page["results"]) == ([1, 3], "unavailable")
    log.answer = log.service
    assert await log.numbers(outcome="waiting") == [3]


async def test_refused_events_of_both_sides_are_one_list(log: Log) -> None:
    """Break: one side left out, the two not merged by time, or a page's edge given to
    the service as an event it never heard of."""
    for number in range(1, 131):
        # The service has no record of event 50 and 100, where a page ends.
        log.event(number, **({"led_to": "refused"} if number % 2 else FINAL))
    log.event(131, led_to="started")
    assert await log.numbers(outcome="refused") == list(range(1, 131))


async def test_a_name_and_an_outcome_are_searched_to_the_end(log: Log) -> None:
    """Break: only the service's first answer looked at, so the one match past it is not
    found, or the name left out."""
    for number in range(1, 601):
        log.event(number, led_to="workflow_off")
    log.event(601, name="Hotfix", led_to="workflow_off")
    log.event(602, name="Hotfix", led_to="started")
    assert await log.numbers(run="hotfix", outcome="workflow_off") == [601]
    assert len(log.service.asked) == 2


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("NIGHT", [1, 2, 4]),
        ("a_b", [2]),
        ("100%", [3]),
        ("/", [3]),
        ("", [1, 2, 3, 4]),
        ("none", []),
    ],
)
async def test_a_run_is_found_by_part_of_its_name_or_lane(
    log: Log, text: str, found: list[int]
) -> None:
    """Break: `%` or `_` taken as a wildcard, case minded, or the lane not searched."""
    log.event(1, name="Nightly aXb")
    log.event(2, name="Nightly a_b")
    log.event(3, name="100% and/or")
    log.event(4, lane="night-shift")
    assert await log.numbers(run=text) == found


@pytest.mark.parametrize("outcome", [None, "started", "refused"])
async def test_a_time_search_has_its_first_moment_and_not_its_last(
    log: Log, outcome: str | None
) -> None:
    """Break: either end a moment off, an offset dropped, or the service not told, so
    that it reads the whole log for the app to throw away."""
    for number in range(1, 6):
        log.event(number, **(FINAL if outcome == "refused" else {"led_to": "started"}))
    east = "+05:30"
    asked = {"from": "2026-12-22T05:26:00" + east, "to": "2026-12-22T05:28:00" + east}
    if outcome:
        asked["outcome"] = outcome
    assert await log.numbers(**asked) == [3, 4]
    if outcome:
        told = log.service.asked[0]
        assert [datetime.fromisoformat(told[name]) for name in ("from", "to")] == [
            NOW - timedelta(minutes=4),
            NOW - timedelta(minutes=2),
        ]


@pytest.mark.parametrize(
    ("outcome", "found"), [(None, [1, 2]), ("not_delivered", [1]), ("refused", [2])]
)
async def test_a_log_has_only_its_own_workflows_events(
    log: Log, outcome: str | None, found: list[int]
) -> None:
    """Break: another workflow's events in the list, which its viewer may not read."""
    for number, workflow in enumerate([WORKFLOW, ADMINS_WORKFLOW]):
        log.event(2 * number + 1, workflow=workflow, **FAILING)
        log.event(2 * number + 2, workflow=workflow, **FINAL)
    assert await log.numbers(**({"outcome": outcome} if outcome else {})) == found


@pytest.mark.parametrize("viewer", [STRANGER, ADMIN], ids=["stranger", "admin"])
async def test_someone_elses_log_is_not_found_and_not_asked_for(
    log: Log, viewer: Principal
) -> None:
    """Break: the read rule left off the rows, or the service asked before it."""
    log.event(1, led_to="started")
    answer = await log.get(viewer, LOG)
    assert (answer.status_code, log.calls) == (404, [])
    assert answer.json() == {"detail": "Workflow not found"}


async def test_a_shared_viewer_reads_the_owners_rows_and_may_not_act(log: Log) -> None:
    """Break: the viewer shown other rows, or a claim in the owner's name."""
    log.event(1, led_to="started")
    log.event(2, **FAILING)
    assert await log.page(SHAREE) == await log.page(OWNER)
    claims = [_claim(call) for call in log.calls]
    assert [(claim["sub"], claim["may_act"]) for claim in claims] == [
        (SHAREE.user_id, False),
        (OWNER.user_id, True),
    ]


async def test_a_page_after_an_event_that_is_not_here_is_refused(log: Log) -> None:
    """Break: an empty page that reads as the end of the log, or another workflow's
    event taken as a place in this one."""
    log.event(1)
    log.event(2, workflow=ADMINS_WORKFLOW)
    for before in (2, 3):
        answer = await log.get(OWNER, LOG, params={"before": str(UUID(int=before))})
        assert (answer.status_code, answer.json()) == (422, {"detail": NO_SUCH_PAGE})
    assert log.calls == []


@pytest.mark.parametrize(
    "asked",
    [
        {"before": "a&limit=9/../../admin#x"},
        {"outcome": "made up"},
        {"from": "yesterday"},
        {"to": "2026-12-22T00:00:00"},
        {"from": "0001-01-01T00:00:00+14:00"},
        {"to": "9999-12-31T23:59:59-12:00"},
        {"run": "a\0b"},
    ],
    ids=[
        "no id",
        "no outcome",
        "no time",
        "no offset",
        "before any date",
        "after any date",
        "no text",
    ],
)
async def test_a_search_that_makes_no_sense_is_refused_without_a_call(
    log: Log, asked: dict[str, str]
) -> None:
    """Break: the values taken as any text and passed on, or one that Postgres can't be
    given (a NUL, a time UTC has no date for) read as a failure of ours."""
    answer = await log.get(OWNER, LOG, params=asked)
    assert (answer.status_code, log.calls) == (422, [])


async def test_no_connection_is_held_while_the_service_works(log: Log) -> None:
    """Break: a call inside the transaction, so a slow service uses up the pool."""
    for number in range(1, 601):
        log.event(number, led_to="refused")
    log.event(601, **FINAL)
    await log.numbers(outcome="refused", run="run 60")
    steps = log.store.log
    assert steps.count("call") > 1
    for place, step in enumerate(steps):
        assert step != "call" or steps[place - 1] in ("commit", "call")


async def test_no_event_means_no_call(log: Log) -> None:
    """Break: the service asked for the records of nothing, which it reads as a search
    for the newest."""
    assert await log.page() == {"events": [], "next": None, "results": "ok"}
    assert log.calls == []
