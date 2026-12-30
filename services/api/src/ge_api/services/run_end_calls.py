"""Read a workflow owner's run-ended event, and log the calls refused (ADR-0093)."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from email.message import Message
from typing import Any, Literal
from uuid import UUID

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, ValidationError, model_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import TraceRun
from ge_api.services.trace_ingest import (
    DEFAULT_LANE,
    Lane,
    Name,
    is_run,
    log_event_call,
    require_indexable,
)
from ge_cli_core.workflow_outcomes import WorkflowOutcomes

logger = logging.getLogger(__name__)

EVENT_TYPE = "workflow.run.ended"

RefusalCode = Literal[
    "wrong_type", "wrong_version", "no_run", "bad_field", "not_json", "unknown_run"
]

_MESSAGES: dict[RefusalCode, str] = {
    "wrong_type": f'type must be "{EVENT_TYPE}"; to end the run with no event, leave '
    "out type and version",
    "wrong_version": "version must be the number 1",
    "no_run": "run is missing; send the name the run's batches carry",
    "bad_field": "send type, version and run, with optional lane and outcomes "
    "for the whole run",
    "not_json": "send one JSON object, with the header Content-Type: application/json",
    "unknown_run": "this workflow has no run of that name in that lane; without lane, "
    f'the lane is "{DEFAULT_LANE}"',
}


class _NamedRun(BaseModel):
    """The run an event is about, by the names its batches carry."""

    lane: Lane = DEFAULT_LANE
    run: Name

    @model_validator(mode="after")
    def _names_fit(self) -> _NamedRun:
        """Refuse names too long together, which no run can have."""
        require_indexable(lane=self.lane, run=self.run)
        return self


class RunEndedEvent(_NamedRun):
    """The owner's one event that a whole run has ended."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["workflow.run.ended"]
    version: Literal[1]
    outcomes: WorkflowOutcomes | None = None


class EventRefused(Exception):
    """An event that was not taken: its code, what to send instead, and the run it
    named, if any."""

    def __init__(
        self,
        code: RefusalCode,
        message: str | None = None,
        named: _NamedRun | None = None,
    ) -> None:
        """Say *message*, or what the code always says."""
        self.code = code
        self.message = message or _MESSAGES[code]
        self.named = named
        super().__init__(code)


def read_object(content_type: str, body: bytes) -> dict[str, Any]:
    """The JSON object sent; refused without a JSON content type, as FastAPI does, so
    another site's form can't end a signed-in owner's run."""
    header = Message()
    header["content-type"] = content_type
    subtype = header.get_content_subtype()
    if header.get_content_maintype() != "application" or not (
        subtype == "json" or subtype.endswith("+json")
    ):
        raise EventRefused("not_json")
    try:
        sent = json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise EventRefused("not_json") from exc
    if not isinstance(sent, dict):
        raise EventRefused("not_json")
    return sent


def is_event(sent: dict[str, Any]) -> bool:
    """Whether *sent* means to be an event; without either field it is a plain end. A
    null one counts as sent: no caller from before events could send the field."""
    return "type" in sent or "version" in sent


def read_event(sent: dict[str, Any]) -> RunEndedEvent:
    """The event in *sent*, or `EventRefused` with the first thing to put right, which
    never repeats what was sent."""
    try:
        named = _NamedRun.model_validate(
            {name: sent[name] for name in ("lane", "run") if name in sent}
        )
    except ValidationError:
        named = None
    if sent.get("type") != EVENT_TYPE:
        raise EventRefused("wrong_type", named=named)
    version = sent.get("version")
    # `type`, since pydantic takes JSON's true and 1.0 as 1.
    if type(version) is not int or version != 1:
        raise EventRefused("wrong_version", named=named)
    run = sent.get("run")
    if run is None or (isinstance(run, str) and not run.strip()):
        raise EventRefused("no_run")
    try:
        return RunEndedEvent.model_validate(sent)
    except ValidationError as exc:
        errors = exc.errors(include_context=False, include_input=False)
        first = errors[0]
        message = None
        if all(error["type"] != "extra_forbidden" for error in errors):
            where = "".join(f"{part}: " for part in first["loc"])
            message = where + first["msg"].removeprefix("Value error, ")
        raise EventRefused("bad_field", message, named) from exc


async def log_refusal(
    sessions: async_sessionmaker[AsyncSession], workflow_id: UUID, refused: EventRefused
) -> None:
    """Save the refused call in a transaction of its own, with the run it named when
    this workflow has it."""
    try:
        async with sessions.begin() as session:
            run_id = None
            if refused.named is not None and refused.code != "unknown_run":
                run_id = await session.scalar(
                    sa.select(TraceRun.run_id).where(
                        is_run(workflow_id, refused.named.lane, refused.named.run)
                    )
                )
            await log_event_call(
                session, workflow_id, refused.code, at=datetime.now(UTC), run_id=run_id
            )
    except IntegrityError:
        # The workflow or the run was deleted meanwhile, and its log with it.
        logger.info("refused run-ended call not logged workflow_id=%s", workflow_id)


__all__ = [
    "EVENT_TYPE",
    "EventRefused",
    "RefusalCode",
    "RunEndedEvent",
    "is_event",
    "log_refusal",
    "read_event",
    "read_object",
]
