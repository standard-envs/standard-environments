"""A workflow's event log: the app's run-ended events, in the app's order, each with
what the refinement service says came of it (ADR-0093)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException, status
from pydantic import AfterValidator, AwareDatetime, BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import TraceRun, WorkflowRunEvent
from ge_api.services.refinement_claim import OwnedWorkflows
from ge_api.services.refinement_service import UNAVAILABLE, RefinementService

logger = logging.getLogger(__name__)

NO_SUCH_PAGE = "This page of events can't be opened. Go back to the newest events."
#: As many as a page of the workflow's runs has (`trace_reads.list_workflow_runs`).
PAGE = 50
#: The refinement service's `LONGEST_PAGE`: the most events its search gives at once.
SERVICE_PAGE = 500
_ERROR = "Refinement answered with an error."
_REFUSED = "Refinement refused this end event."
#: What a person reads for an event's `last_error`; any other code is `_ERROR`.
_PROBLEMS = {
    "no_answer": "Refinement did not answer.",
    "facts_changed": _REFUSED,
    "not_understood": _REFUSED,
}

#: The app knows `not_delivered`, either side `refused`, and the service the rest.
EventOutcome = Literal[
    "not_delivered",
    "refused",
    "started",
    "waiting",
    "waiting_for_group",
    "workflow_off",
    "failed",
]


def _in_utc(when: datetime) -> datetime:
    """*when* in UTC; Postgres can't be asked for a time that UTC has no date for."""
    try:
        return when.astimezone(UTC)
    except OverflowError:
        raise ValueError("this time has no date in UTC") from None


def _no_nul(text: str) -> str:
    """Refuse NUL, which Postgres can't compare a name with."""
    if "\x00" in text:
        raise ValueError("a run's name can't hold NUL")
    return text


EventTime = Annotated[AwareDatetime, AfterValidator(_in_utc)]
RunText = Annotated[str, AfterValidator(_no_nul)]


class WorkflowEventRun(BaseModel):
    """The run an event ended."""

    id: UUID
    lane: str
    name: str


class WorkflowEventDelivery(BaseModel):
    """How far the app has come with telling the refinement service of an event."""

    state: Literal["waiting", "retrying", "delivered", "refused"]
    attempts: int
    next_attempt_at: datetime | None
    delivered_at: datetime | None
    problem: str | None


class WorkflowEventResult(BaseModel):
    """What the refinement service says came of an event by now."""

    outcome: str
    summary: str
    round: str | None


class WorkflowEventRead(BaseModel):
    """One event; no result means that the service has no record of it, unless the
    page's `results` is `unavailable`."""

    id: UUID
    kind: Literal["event"]
    at: datetime
    run: WorkflowEventRun
    delivery: WorkflowEventDelivery
    result: WorkflowEventResult | None


class WorkflowEventsRead(BaseModel):
    """A page of a workflow's events, newest first, and the event to ask on after."""

    events: list[WorkflowEventRead]
    next: UUID | None
    results: Literal["ok", "unavailable"]


@dataclass(frozen=True)
class EventSearch:
    """Which events a page is of; a time search has its first moment, not its last."""

    before: UUID | None = None
    run: str = ""
    outcome: EventOutcome | None = None
    since: datetime | None = None
    until: datetime | None = None


class _Record(BaseModel):
    """The part of one of the service's event records that the log shows."""

    id: UUID
    outcome: str
    summary: str
    round: str | None = None


class _Records(BaseModel):
    """The service's answer to a search of a workflow's events."""

    events: list[_Record]


type _Row = tuple[WorkflowRunEvent, TraceRun]


class _BothSides:
    """One person's reads of one workflow's events, from the app and the service."""

    def __init__(
        self,
        session: AsyncSession,
        refinement: RefinementService,
        viewer_id: str,
        workflow: OwnedWorkflows,
    ) -> None:
        """Read the one workflow of *workflow*, which the viewer is known to read."""
        self._session = session
        self._refinement = refinement
        self._viewer_id = viewer_id
        self._workflow = workflow
        (self.workflow_id,) = workflow.workflow_ids

    async def rows(self, statement: sa.Select[Any]) -> list[Any]:
        """What *statement* finds, with the connection given back: a slow service must
        not hold one of the app's few."""
        found = list(await self._session.execute(statement))
        await self._session.commit()
        return found

    async def records(
        self, params: dict[str, str | int | list[str]]
    ) -> dict[UUID, _Record]:
        """The service's records of the events *params* pick, in its order, or 503."""
        # Review (pre-push), shown invalid: "a search it refuses reads as an outage".
        # The route refuses what a caller can get wrong; the rest is the app's fault.
        answer = await self._refinement.read(
            self._viewer_id,
            self._workflow,
            f"/v1/workflows/{self.workflow_id}/events",
            params,
        )
        try:
            return {one.id: one for one in _Records.model_validate(answer).events}
        except ValidationError as exc:
            # Only how many: the error's own text quotes what the service sent.
            logger.error(
                "refinement service sent events that can't be read owner=%s: %s errors",
                self._workflow.owner_id,
                exc.error_count(),
            )
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, UNAVAILABLE
            ) from None


async def read_events(
    session: AsyncSession,
    refinement: RefinementService,
    viewer_id: str,
    workflow: OwnedWorkflows,
    search: EventSearch,
) -> WorkflowEventsRead:
    """One page of the workflow's events for a viewer known to read it. 422 when
    `before` is no event of it, 503 when only the service could answer and doesn't."""
    sides = _BothSides(session, refinement, viewer_id, workflow)
    event = WorkflowRunEvent
    statement = (
        sa.select(event, TraceRun)
        .join(TraceRun, TraceRun.run_id == event.run_id)
        .where(event.workflow_id == sides.workflow_id)
        .order_by(event.at.desc(), event.event_id.desc())
        .limit(PAGE + 1)
    )
    until = search.until
    if search.before is not None:
        at = await _time_of(sides, search.before)
        # `at <=` lets the index start there; an OR alone reads every newer row first.
        statement = statement.where(
            event.at <= at, sa.or_(event.at < at, event.event_id < search.before)
        )
        # The service may never have heard of `before`, so it is told the time instead.
        after = at + timedelta(microseconds=1)
        until = after if until is None else min(until, after)
    if search.since is not None:
        statement = statement.where(event.at >= search.since)
    if search.until is not None:
        statement = statement.where(event.at < search.until)
    if search.run:
        statement = statement.where(
            sa.or_(
                TraceRun.lane.icontains(search.run, autoescape=True),
                TraceRun.name.icontains(search.run, autoescape=True),
            )
        )
    records: dict[UUID, _Record] = {}
    if search.outcome is None:
        rows = await sides.rows(statement)
    elif search.outcome == "not_delivered":
        rows = await sides.rows(
            statement.where(event.delivered_at.is_(None), event.refused_at.is_(None))
        )
    else:
        rows, records = await _by_result(sides, statement, search, until)
        if search.outcome == "refused":
            rows += await sides.rows(statement.where(event.refused_at.is_not(None)))
            rows.sort(key=lambda row: (row[0].at, row[0].event_id), reverse=True)
    return await _page(sides, rows, records)


async def _time_of(sides: _BothSides, event_id: UUID) -> datetime:
    """When the workflow's event *event_id* came, or 422 when it has none of that id."""
    found = await sides.rows(
        sa.select(WorkflowRunEvent.at).where(
            WorkflowRunEvent.workflow_id == sides.workflow_id,
            WorkflowRunEvent.event_id == event_id,
        )
    )
    if not found:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, NO_SUCH_PAGE)
    at: datetime = found[0][0]
    return at


async def _by_result(
    sides: _BothSides,
    statement: sa.Select[Any],
    search: EventSearch,
    until: datetime | None,
) -> tuple[list[_Row], dict[UUID, _Record]]:
    """The app's rows of the events with an outcome that only the service knows, and its
    records of them: its search read on until the page is full or it has no more."""
    # With a name, most of an answer can be other runs' events, so each one is long.
    size = SERVICE_PAGE if search.run else PAGE + 1
    asked: dict[str, str | int | list[str]] = {
        "outcome": str(search.outcome),
        "limit": size,
    }
    if search.since is not None:
        asked["from"] = search.since.isoformat()
    if until is not None:
        asked["to"] = until.isoformat()
    # A refused event's record has other facts under its id, so it isn't the event's.
    kept = statement.where(WorkflowRunEvent.refused_at.is_(None))
    rows: list[_Row] = []
    records: dict[UUID, _Record] = {}
    # Review (pre-push), shown invalid: "this can go on for ever, and out of order".
    # Each answer is only of events older than the last one, so it ends where the log
    # does. The service keeps the `at` and the id that the app sent, which never change,
    # so its order is the app's.
    while True:
        said = await sides.records(asked)
        if said:
            records |= said
            rows += await sides.rows(kept.where(WorkflowRunEvent.event_id.in_(said)))
        if len(rows) > PAGE or len(said) < size:
            return rows, records
        asked["before"] = str(list(said)[-1])


async def _page(
    sides: _BothSides, rows: list[_Row], records: dict[UUID, _Record]
) -> WorkflowEventsRead:
    """The first of *rows* as a page. The service is asked once for the records that
    *records* lacks; without its answer the rows are there and `results` says so."""
    shown = rows[:PAGE]
    lacking = [
        event.event_id
        for event, _run in shown
        if event.refused_at is None and event.event_id not in records
    ]
    results: Literal["ok", "unavailable"] = "ok"
    if lacking:
        try:
            records = records | await sides.records(
                {"ids": [str(one) for one in lacking], "limit": len(lacking)}
            )
        except HTTPException:
            results = "unavailable"
    return WorkflowEventsRead(
        events=[_read(event, run, records) for event, run in shown],
        next=shown[-1][0].event_id if len(rows) > PAGE else None,
        results=results,
    )


def _read(
    event: WorkflowRunEvent, run: TraceRun, records: dict[UUID, _Record]
) -> WorkflowEventRead:
    """One event as a person may read it: no key prefix and no error code."""
    record = None if event.refused_at else records.get(event.event_id)
    return WorkflowEventRead(
        id=event.event_id,
        kind="event",
        at=event.at,
        run=WorkflowEventRun(id=run.run_id, lane=run.lane, name=run.name),
        delivery=WorkflowEventDelivery(
            state=_state(event),
            attempts=event.attempts,
            next_attempt_at=event.next_attempt_at,
            delivered_at=event.delivered_at,
            problem=event.last_error and _PROBLEMS.get(event.last_error, _ERROR),
        ),
        result=None
        if record is None
        else WorkflowEventResult(
            outcome=record.outcome, summary=record.summary, round=record.round
        ),
    )


def _state(
    event: WorkflowRunEvent,
) -> Literal["waiting", "retrying", "delivered", "refused"]:
    """Where an event's delivery stands."""
    if event.refused_at is not None:
        return "refused"
    if event.delivered_at is not None:
        return "delivered"
    return "retrying" if event.attempts else "waiting"
