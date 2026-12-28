"""Loop settings an owner saves before the refinement service is there, and their one
handoff to it (ADR-0110)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from time import monotonic
from typing import Annotated, Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from fastapi import HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import TraceFolder, WorkflowStagedSetting
from ge_api.services.data_removals import LANE_DELETING, has_open_lane_removal
from ge_api.services.live_changes import notify_refinement
from ge_api.services.refinement_roles import RefinementRefused
from ge_api.services.refinement_service import UNAVAILABLE
from ge_api.services.trace_ingest import Lane
from ge_api.services.traces import TraceNotFound, require_owned_folder
from ge_core.ports.identity import Principal

SERVICE_ON = "Refinement is on. Save this in its settings."
HANDING_OVER = "Saved settings are being sent to Refinement. Try again in a moment."
#: How long a handoff has its rows to itself; after a crash another can start then.
CLAIM = timedelta(minutes=10)
#: It starts no call later than this. Cloud Run ends one after 5 minutes at most, so
#: none outlasts the claim.
_STARTS_CALLS = timedelta(minutes=4)
_FREE = {"claim_id": None, "claim_until": None}
#: Sent last and in this order: the service notes the CLI in force with a model.
_AGENT = ("cli", "model", "effort")

#: Tells a press which rounds' pages changed.
Heard = Callable[[list[str]], Awaitable[None]]
#: Saves one setting at the service by its name and body, or raises what it answers.
Send = Callable[[str, dict[str, Any], Heard], Awaitable[object]]


class StagedSettingWrite(BaseModel):
    """A setting's value, of the workflow or of *lane*; empty text or null clears it."""

    model_config = ConfigDict(extra="forbid")

    # Review, shown invalid: `SettingValue` says why there is no size limit. The service
    # takes a number as its digits, and no object: it has no setting called `agent`.
    value: StrictInt | Annotated[StrictStr, Field(pattern=r"^[^\x00]*$")] | None
    lane: Lane | None = None


class StagedSettingRead(BaseModel):
    """One setting kept until the service takes it."""

    model_config = ConfigDict(from_attributes=True)

    #: Empty for the whole workflow's.
    lane: str
    name: str
    value: str
    saved_at: datetime


class StagedSettingsRead(BaseModel):
    """What is staged for a workflow and one of its lanes."""

    settings: list[StagedSettingRead]


class StagedLeft(BaseModel):
    """A setting the service has not taken."""

    model_config = ConfigDict(from_attributes=True)

    lane: str
    name: str
    value: str
    #: The service's sentence; None for one not refused, which waits for its turn.
    reason: str | None


class StagedHandoffRead(BaseModel):
    """What a handoff left here."""

    staged_left: list[StagedLeft]


@dataclass(frozen=True)
class Handoff:
    """One handoff's claim, and what came of the rows that had their turn."""

    claim_id: UUID
    left: list[StagedLeft] = field(default_factory=list)
    #: The lane and name of each row the service took.
    taken: set[tuple[str, str]] = field(default_factory=set)
    #: The rounds whose pages changed.
    rounds: list[str] = field(default_factory=list)


async def read_staged_settings(
    session: AsyncSession,
    principal: Principal,
    workflow_id: UUID,
    lane: str,
    *,
    all_lanes: bool = False,
) -> StagedSettingsRead:
    """What the owner staged for the workflow and for *lane* (or all lanes)."""
    # `require_owned_folder` locks the workflow, which a read has no need of.
    owned = await session.scalar(
        sa.select(TraceFolder.folder_id).where(
            TraceFolder.folder_id == workflow_id,
            TraceFolder.owner_id == principal.user_id,
        )
    )
    if owned is None:
        raise TraceNotFound
    filters = [WorkflowStagedSetting.workflow_id == workflow_id]
    if not all_lanes:
        filters.append(WorkflowStagedSetting.lane.in_(("", lane)))
    rows = await session.scalars(
        sa.select(WorkflowStagedSetting)
        .where(*filters)
        .order_by(WorkflowStagedSetting.lane, WorkflowStagedSetting.name)
        .execution_options(populate_existing=True)
    )
    return StagedSettingsRead(
        settings=[StagedSettingRead.model_validate(row) for row in rows]
    )


async def read_staged_left(
    session: AsyncSession, workflow_id: UUID
) -> list[StagedLeft]:
    """Every setting of the workflow and its lanes that the service has not taken."""
    rows = await session.scalars(
        sa.select(WorkflowStagedSetting)
        .where(WorkflowStagedSetting.workflow_id == workflow_id)
        .execution_options(populate_existing=True)
    )
    return [StagedLeft.model_validate(row) for row in sorted(rows, key=_turn)]


async def _refuse_claimed(
    session: AsyncSession, workflow_id: UUID, *which: sa.ColumnElement[bool]
) -> None:
    """Refuse while a handoff is sending any of the workflow's rows, or of *which*."""
    claimed = await session.scalar(
        sa.select(WorkflowStagedSetting.name).where(
            WorkflowStagedSetting.workflow_id == workflow_id,
            WorkflowStagedSetting.claim_until > sa.func.now(),
            *which,
        )
    )
    if claimed is not None:
        raise RefinementRefused("handing_over", HANDING_OVER)


async def save_staged_setting(
    session: AsyncSession,
    principal: Principal,
    workflow_id: UUID,
    name: str,
    sent: StagedSettingWrite,
    *,
    service_on: bool,
) -> None:
    """Keep or clear one setting for its owner. With the service there it can only be
    cleared, so that a value has one place to be saved."""
    await require_owned_folder(session, principal, workflow_id)
    lane = sent.lane or ""
    if await has_open_lane_removal(session, workflow_id, lane):
        raise RefinementRefused("lane_deleting", LANE_DELETING)
    this = (WorkflowStagedSetting.lane == lane, WorkflowStagedSetting.name == name)
    await _refuse_claimed(session, workflow_id, *this)
    value = "" if sent.value is None else str(sent.value)
    # Review, shown invalid: the service too clears a setting saved as blank text.
    if not value.strip():
        await session.execute(
            sa.delete(WorkflowStagedSetting)
            .where(WorkflowStagedSetting.workflow_id == workflow_id, *this)
            .execution_options(synchronize_session=False)
        )
    elif service_on:
        raise RefinementRefused("refinement_on", SERVICE_ON)
    else:
        kept = {"value": value, "saved_at": sa.func.now(), "reason": None, **_FREE}
        await session.execute(
            insert(WorkflowStagedSetting)
            .values(workflow_id=workflow_id, lane=lane, name=name, value=value)
            .on_conflict_do_update(
                index_elements=["workflow_id", "lane", "name"], set_=kept
            )
        )
    await notify_refinement(session, workflow_id)


def _turn(row: WorkflowStagedSetting) -> tuple[str, int, str]:
    """The workflow's before its lanes', and the agent's last within each."""
    late = _AGENT.index(row.name) + 1 if row.name in _AGENT else 0
    return row.lane, late, row.name


async def hand_over(
    session: AsyncSession,
    principal: Principal,
    workflow_id: UUID,
    send: Send,
    *,
    replacing: tuple[str, str] | None = None,
) -> Handoff:
    """Send the owner's staged settings, forget what the service takes and return the
    rest. It commits. A refused row of lane and name *replacing* stays claimed."""
    ends = monotonic() + _STARTS_CALLS.total_seconds()
    await require_owned_folder(session, principal, workflow_id)
    await _refuse_claimed(session, workflow_id)
    found = await session.scalars(
        sa.select(WorkflowStagedSetting)
        .where(WorkflowStagedSetting.workflow_id == workflow_id)
        .execution_options(populate_existing=True)
    )
    rows = sorted(found, key=_turn)
    handoff = Handoff(uuid4())
    if rows:
        await session.execute(
            sa.update(WorkflowStagedSetting)
            .where(WorkflowStagedSetting.workflow_id == workflow_id)
            .values(claim_id=handoff.claim_id, claim_until=sa.func.now() + CLAIM)
            .execution_options(synchronize_session=False)
        )
    # The claim is held over the calls, never a lock or a connection (ADR-0110).
    await session.commit()
    if not rows:
        return handoff
    kept = None
    try:
        await _send_each(rows, send, handoff, ends)
        kept = replacing
    finally:
        await _settle(session, workflow_id, rows, handoff, kept)
    return handoff


async def _send_each(
    rows: list[WorkflowStagedSetting], send: Send, handoff: Handoff, ends: float
) -> None:
    """Send each row and note in *handoff* what came of it. Raises 503 at the first
    that gets no answer, or once a call could outlast the claim."""
    #: The lanes, or "" for the workflow, whose CLI or model was refused.
    unsettled: set[str] = set()

    async def heard(names: list[str]) -> None:
        """Note whose pages to tell once the rows are settled."""
        handoff.rounds.extend(names)

    for row in rows:
        reason = None
        # A lane can run on the workflow's CLI, never on another lane's.
        if row.name not in _AGENT or unsettled.isdisjoint(("", row.lane)):
            if monotonic() >= ends:
                raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, UNAVAILABLE)
            body = {"value": row.value} | ({"lane": row.lane} if row.lane else {})
            try:
                await send(row.name, body, heard)
            except HTTPException as exc:
                if exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
                    raise
                reason = str(exc.detail)
                if row.name in ("cli", "model"):
                    unsettled.add(row.lane)
            else:
                handoff.taken.add((row.lane, row.name))
                continue
        handoff.left.append(
            StagedLeft(lane=row.lane, name=row.name, value=row.value, reason=reason)
        )


async def _settle(
    session: AsyncSession,
    workflow_id: UUID,
    rows: list[WorkflowStagedSetting],
    handoff: Handoff,
    kept: tuple[str, str] | None,
) -> None:
    """Forget the rows the service took, release the others but *kept*, and tell the
    workflow's pages. A row cleared or claimed by another since is left alone."""
    # The workflow first, as every writer of these rows does.
    await session.execute(
        sa.select(TraceFolder.folder_id)
        .where(TraceFolder.folder_id == workflow_id)
        .with_for_update()
    )
    reasons = {(one.lane, one.name): one.reason for one in handoff.left}
    for row in rows:
        key = (row.lane, row.name)
        this = (
            WorkflowStagedSetting.workflow_id == workflow_id,
            WorkflowStagedSetting.lane == row.lane,
            WorkflowStagedSetting.name == row.name,
            WorkflowStagedSetting.claim_id == handoff.claim_id,
        )
        change: sa.Delete | sa.Update
        if key in handoff.taken:
            change = sa.delete(WorkflowStagedSetting).where(*this)
        else:
            values: dict[str, Any] = {"reason": reasons.get(key, row.reason)}
            # The owner's save comes next, and is a call as long as any other.
            values |= {"claim_until": sa.func.now() + CLAIM} if key == kept else _FREE
            change = sa.update(WorkflowStagedSetting).where(*this).values(**values)
        await session.execute(change.execution_options(synchronize_session=False))
    await notify_refinement(session, workflow_id, rounds=dict.fromkeys(handoff.rounds))
    await session.commit()


async def forget_replaced(session: AsyncSession, claim_id: UUID) -> None:
    """Forget the row a handoff kept claimed: its owner's new value was sent."""
    await session.execute(
        sa.delete(WorkflowStagedSetting)
        .where(WorkflowStagedSetting.claim_id == claim_id)
        .execution_options(synchronize_session=False)
    )


async def release_replaced(session: AsyncSession, claim_id: UUID) -> None:
    """Let that row go again if it is still there: the new value was refused."""
    await session.execute(
        sa.update(WorkflowStagedSetting)
        .where(WorkflowStagedSetting.claim_id == claim_id)
        .values(**_FREE)
        .execution_options(synchronize_session=False)
    )
