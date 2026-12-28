"""Loop settings an owner saves before the refinement service is there, and their one
handoff to it (ADR-0110)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import TraceFolder, WorkflowStagedSetting
from ge_api.services.data_removals import LANE_DELETING, has_open_lane_removal
from ge_api.services.live_changes import notify_refinement
from ge_api.services.refinement_roles import RefinementRefused
from ge_api.services.trace_ingest import Lane
from ge_api.services.traces import TraceNotFound, require_owned_folder
from ge_core.ports.identity import Principal

SERVICE_ON = "Refinement is on. Save this in its settings."
#: Sent last and in this order: the service notes the CLI in force with a model.
_AGENT = ("cli", "model", "effort")

#: Tells a press which rounds' pages changed.
Heard = Callable[[list[str]], Awaitable[None]]
#: Saves one setting at the service by its name and body, or raises what it answers.
Send = Callable[[str, dict[str, Any], Heard], Awaitable[object]]


class StagedSettingWrite(BaseModel):
    """A setting's value, of the workflow or of *lane*; empty text or null clears it."""

    model_config = ConfigDict(extra="forbid")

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
    """A setting the handoff left here."""

    lane: str
    name: str
    value: str
    #: The service's sentence; None for one that waits for a refused CLI or model.
    reason: str | None


async def read_staged_settings(
    session: AsyncSession, principal: Principal, workflow_id: UUID, lane: str
) -> StagedSettingsRead:
    """What the owner staged for the workflow and for *lane*."""
    # `require_owned_folder` locks the workflow, which a read has no need of.
    owned = await session.scalar(
        sa.select(TraceFolder.folder_id).where(
            TraceFolder.folder_id == workflow_id,
            TraceFolder.owner_id == principal.user_id,
        )
    )
    if owned is None:
        raise TraceNotFound
    rows = await session.scalars(
        sa.select(WorkflowStagedSetting)
        .where(
            WorkflowStagedSetting.workflow_id == workflow_id,
            WorkflowStagedSetting.lane.in_(("", lane)),
        )
        .order_by(WorkflowStagedSetting.lane, WorkflowStagedSetting.name)
        .execution_options(populate_existing=True)
    )
    return StagedSettingsRead(
        settings=[StagedSettingRead.model_validate(row) for row in rows]
    )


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
    value = "" if sent.value is None else str(sent.value)
    if not value.strip():
        await clear_staged_setting(session, workflow_id, lane, name)
    elif service_on:
        raise RefinementRefused("refinement_on", SERVICE_ON)
    else:
        kept = {"value": value, "saved_at": sa.func.now()}
        await session.execute(
            insert(WorkflowStagedSetting)
            .values(workflow_id=workflow_id, lane=lane, name=name, value=value)
            .on_conflict_do_update(
                index_elements=["workflow_id", "lane", "name"], set_=kept
            )
        )
    await notify_refinement(session, workflow_id)


async def clear_staged_setting(
    session: AsyncSession, workflow_id: UUID, lane: str, name: str
) -> None:
    """Forget one setting, if it is staged."""
    await session.execute(
        sa.delete(WorkflowStagedSetting)
        .where(
            WorkflowStagedSetting.workflow_id == workflow_id,
            WorkflowStagedSetting.lane == lane,
            WorkflowStagedSetting.name == name,
        )
        .execution_options(synchronize_session=False)
    )


def _turn(row: WorkflowStagedSetting) -> tuple[str, int, str]:
    """The workflow's before its lanes', and the agent's last within each."""
    late = _AGENT.index(row.name) + 1 if row.name in _AGENT else 0
    return row.lane, late, row.name


async def hand_over(
    session: AsyncSession, workflow_id: UUID, send: Send
) -> list[StagedLeft]:
    """Send every staged setting of a workflow, forget what the service takes, and
    return the rest. Call it with no lock held; it commits."""
    # Held over the calls on purpose (ADR-0110): a second press waits here, so an older
    # value never lands after the one that replaced it. Usually there are none.
    rows = await session.scalars(
        sa.select(WorkflowStagedSetting)
        .where(WorkflowStagedSetting.workflow_id == workflow_id)
        .order_by(WorkflowStagedSetting.lane, WorkflowStagedSetting.name)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    taken: list[WorkflowStagedSetting] = []
    left: list[StagedLeft] = []
    rounds: list[str] = []
    #: The lanes, or "" for the workflow, whose CLI or model was refused.
    unsettled: set[str] = set()

    async def heard(names: list[str]) -> None:
        """Note whose pages to tell once the rows are gone."""
        rounds.extend(names)

    for row in sorted(rows, key=_turn):
        reason = None
        # A lane can run on the workflow's CLI, never on another lane's.
        if row.name not in _AGENT or unsettled.isdisjoint(("", row.lane)):
            body = {"value": row.value} | ({"lane": row.lane} if row.lane else {})
            try:
                await send(row.name, body, heard)
            except HTTPException as exc:
                # No answer: every row stays, and the same values are sent again later.
                if exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
                    raise
                reason = str(exc.detail)
                if row.name in ("cli", "model"):
                    unsettled.add(row.lane)
            else:
                taken.append(row)
                continue
        left.append(
            StagedLeft(lane=row.lane, name=row.name, value=row.value, reason=reason)
        )
    for row in taken:
        await session.delete(row)
    if taken:
        await notify_refinement(session, workflow_id, rounds=dict.fromkeys(rounds))
    await session.commit()
    return left
