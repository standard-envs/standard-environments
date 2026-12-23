"""Authorized reads of live workflow runs and sessions, using trace-folder access."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import TraceFolder, TraceRun, TraceSession
from ge_api.services.traces import TraceNotFound, readable_trace_folders
from ge_core.live_relay import workflow_run_prefix
from ge_core.ports.identity import Principal


def _finite_total(costs: list[float]) -> float | None:
    """The sum of the session figures, or ``None`` when none exist or it overflows."""
    if not costs:
        return None
    total = sum(costs)
    return total if math.isfinite(total) else None


class WorkflowRunRead(BaseModel):
    """One live workflow run and summed counts across its sessions."""

    run_id: UUID
    workflow_id: UUID
    lane: str
    name: str
    folder: str
    source_url: str | None
    started_at: datetime
    last_event_at: datetime
    ended_at: datetime | None
    session_count: int
    step_count: int
    total_tokens: int | None
    estimated_cost_usd: float | None = None


class WorkflowRunsRead(BaseModel):
    """One page of a workflow's live runs, newest start first."""

    runs: list[WorkflowRunRead]


class WorkflowSessionRead(BaseModel):
    """One live CLI session or subagent in a workflow run, omitting key prefixes."""

    session_id: UUID
    run_id: UUID
    cli: str
    cli_session_id: str
    seat: str | None
    parent_session_id: UUID | None
    parent_cli_session_id: str | None
    model_name: str | None
    step_count: int
    total_tokens: int | None
    estimated_cost_usd: float | None
    trace_group_id: UUID | None
    started_at: datetime
    last_event_at: datetime
    ended_at: datetime | None


class WorkflowRunDetailRead(WorkflowRunRead):
    """One workflow run with its sessions ordered oldest start first."""

    sessions: list[WorkflowSessionRead]


@dataclass(frozen=True, slots=True)
class ResolvedWorkflowSessionStream:
    """Authorized session location used to construct its `LiveRelayReader` prefix."""

    owner_id: str
    workflow_id: UUID
    run_id: UUID
    lane: str
    folder: str
    session_id: UUID

    def live_prefix(self) -> str:
        """The `LiveRelayReader` prefix holding this run's live session batches."""
        run = workflow_run_prefix(
            self.owner_id, self.workflow_id, self.lane, self.folder
        )
        return f"{run}live/"


@dataclass(frozen=True, slots=True)
class ResolvedSavedRun:
    """An authorized run's private folder and current end state."""

    owner_id: str
    lane: str
    folder: str
    ended_at: datetime | None


async def resolve_saved_run(
    session: AsyncSession, principal: Principal, workflow_id: UUID, run_id: UUID
) -> ResolvedSavedRun:
    """Resolve a run only after applying the live workflow reader rule."""
    await _require_workflow_read(session, principal, workflow_id)
    row = (
        await session.execute(
            sa.select(
                TraceFolder.owner_id, TraceRun.lane, TraceRun.folder, TraceRun.ended_at
            )
            .select_from(TraceRun)
            .join(TraceFolder, TraceFolder.folder_id == TraceRun.workflow_id)
            .where(TraceRun.workflow_id == workflow_id, TraceRun.run_id == run_id)
        )
    ).one_or_none()
    if row is None:
        raise TraceNotFound
    return ResolvedSavedRun(*row)


def _run_read(
    run: TraceRun,
    session_count: int,
    step_count: int,
    total_tokens: int | None,
    estimated_cost_usd: float | None = None,
) -> WorkflowRunRead:
    """Project one `TraceRun` row and its summed session counts into wire shape."""
    return WorkflowRunRead(
        run_id=run.run_id,
        workflow_id=run.workflow_id,
        lane=run.lane,
        name=run.name,
        folder=run.folder,
        source_url=run.source_url,
        started_at=run.started_at,
        last_event_at=run.last_event_at,
        ended_at=run.ended_at,
        session_count=session_count,
        step_count=step_count,
        total_tokens=total_tokens,
        estimated_cost_usd=estimated_cost_usd,
    )


def _session_read(
    row: TraceSession, parent_session_id: UUID | None
) -> WorkflowSessionRead:
    """Project one `TraceSession` row into wire shape without `se_key_prefix`."""
    return WorkflowSessionRead(
        session_id=row.session_id,
        run_id=row.run_id,
        cli=row.cli,
        cli_session_id=row.cli_session_id,
        seat=row.seat,
        parent_session_id=parent_session_id,
        parent_cli_session_id=row.parent_cli_session_id,
        model_name=row.model_name,
        step_count=row.step_count,
        total_tokens=row.total_tokens,
        estimated_cost_usd=row.estimated_cost_usd,
        trace_group_id=row.trace_group_id,
        started_at=row.started_at,
        last_event_at=row.last_event_at,
        ended_at=row.ended_at,
    )


async def _require_workflow_read(
    session: AsyncSession, principal: Principal, workflow_id: UUID
) -> None:
    """Raise `TraceNotFound` unless *principal* may read *workflow_id*."""
    if workflow_id not in await readable_trace_folders(
        session, principal, {workflow_id}
    ):
        raise TraceNotFound


async def list_workflow_runs(
    session: AsyncSession,
    principal: Principal,
    workflow_id: UUID,
    *,
    limit: int = 50,
    before: UUID | None = None,
    lane: str | None = None,
) -> list[WorkflowRunRead]:
    """List up to *limit* runs newest first, optionally filtered by lane/cursor."""
    await _require_workflow_read(session, principal, workflow_id)
    stmt = sa.select(TraceRun).where(TraceRun.workflow_id == workflow_id)
    if lane is not None:
        stmt = stmt.where(TraceRun.lane == lane)
    if before is not None:
        anchor_stmt = sa.select(TraceRun.started_at, TraceRun.run_id).where(
            TraceRun.workflow_id == workflow_id, TraceRun.run_id == before
        )
        if lane is not None:
            anchor_stmt = anchor_stmt.where(TraceRun.lane == lane)
        anchor = (await session.execute(anchor_stmt)).one_or_none()
        if anchor is None:
            return []
        anchor_started_at, anchor_run_id = anchor
        # Matches `ix_trace_runs_workflow_id_started_at` (started_at DESC, run_id ASC).
        stmt = stmt.where(
            sa.or_(
                TraceRun.started_at < anchor_started_at,
                sa.and_(
                    TraceRun.started_at == anchor_started_at,
                    TraceRun.run_id > anchor_run_id,
                ),
            )
        )
    # Review note (#4311): no upper clamp on `limit` (CLAUDE.md Code rule 12 forbids
    # caps with no measured incident); callers cursor-page with default 50.
    runs = list(
        await session.scalars(
            stmt.order_by(TraceRun.started_at.desc(), TraceRun.run_id.asc()).limit(
                limit
            )
        )
    )
    if not runs:
        return []
    run_ids = [run.run_id for run in runs]
    grouped = (
        await session.execute(
            sa.select(
                TraceSession.run_id,
                sa.func.count(TraceSession.session_id),
                sa.func.coalesce(sa.func.sum(TraceSession.step_count), 0),
                sa.func.sum(TraceSession.total_tokens),
                sa.func.sum(sa.cast(TraceSession.estimated_cost_usd, sa.Numeric)),
                sa.func.bool_or(
                    sa.and_(
                        TraceSession.last_batch > 0,
                        TraceSession.estimated_cost_usd.is_(None),
                    )
                ),
            )
            .where(TraceSession.run_id.in_(run_ids))
            .group_by(TraceSession.run_id)
        )
    ).all()
    counts = {
        run_id: (
            int(sessions),
            int(steps),
            int(tokens) if tokens is not None else None,
            None
            if unpriced
            else _finite_total([float(cost)] if cost is not None else []),
        )
        for run_id, sessions, steps, tokens, cost, unpriced in grouped
    }
    return [_run_read(run, *counts.get(run.run_id, (0, 0, None, None))) for run in runs]


async def read_workflow_run(
    session: AsyncSession,
    principal: Principal,
    workflow_id: UUID,
    run_id: UUID,
) -> WorkflowRunDetailRead:
    """Read one authorized workflow run and its sessions, oldest start first."""
    await _require_workflow_read(session, principal, workflow_id)
    run = await session.scalar(
        sa.select(TraceRun).where(
            TraceRun.workflow_id == workflow_id, TraceRun.run_id == run_id
        )
    )
    if run is None:
        raise TraceNotFound
    rows = list(
        await session.scalars(
            sa.select(TraceSession)
            .where(TraceSession.run_id == run.run_id)
            .order_by(TraceSession.started_at.asc(), TraceSession.session_id.asc())
        )
    )
    by_cli = {(row.cli, row.cli_session_id): row.session_id for row in rows}
    sessions = [
        _session_read(
            row,
            by_cli.get((row.cli, row.parent_cli_session_id))
            if row.parent_cli_session_id is not None
            and row.parent_cli_session_id != row.cli_session_id
            else None,
        )
        for row in rows
    ]
    step_count = sum(row.step_count for row in rows)
    token_values = [row.total_tokens for row in rows if row.total_tokens is not None]
    total_tokens = sum(token_values) if token_values else None
    unpriced = any(
        row.last_batch > 0 and row.estimated_cost_usd is None for row in rows
    )
    costs = [
        row.estimated_cost_usd for row in rows if row.estimated_cost_usd is not None
    ]
    estimated_cost = None if unpriced else _finite_total(costs)
    return WorkflowRunDetailRead(
        **_run_read(
            run, len(rows), step_count, total_tokens, estimated_cost
        ).model_dump(),
        sessions=sessions,
    )


async def resolve_workflow_session_stream(
    session: AsyncSession,
    principal: Principal,
    workflow_id: UUID,
    session_id: UUID,
) -> ResolvedWorkflowSessionStream | None:
    """Authorize *workflow_id* and resolve the run folder for *session_id*, or None."""
    if workflow_id not in await readable_trace_folders(
        session, principal, {workflow_id}
    ):
        return None
    row = (
        await session.execute(
            sa.select(
                TraceFolder.owner_id,
                TraceRun.run_id,
                TraceRun.lane,
                TraceRun.folder,
                TraceSession.session_id,
            )
            .select_from(TraceSession)
            .join(TraceRun, TraceRun.run_id == TraceSession.run_id)
            .join(TraceFolder, TraceFolder.folder_id == TraceRun.workflow_id)
            .where(
                TraceRun.workflow_id == workflow_id,
                TraceSession.session_id == session_id,
            )
        )
    ).one_or_none()
    if row is None:
        return None
    owner_id, run_id, lane, folder, found_session_id = row
    return ResolvedWorkflowSessionStream(
        owner_id=owner_id,
        workflow_id=workflow_id,
        run_id=run_id,
        lane=lane,
        folder=folder,
        session_id=found_session_id,
    )


async def read_workflow_session(
    session: AsyncSession,
    principal: Principal,
    workflow_id: UUID,
    session_id: UUID,
) -> WorkflowSessionRead | None:
    """Re-verify read access and load the current state of one live session, or None."""
    if workflow_id not in await readable_trace_folders(
        session, principal, {workflow_id}
    ):
        return None
    row = await session.scalar(
        sa.select(TraceSession)
        .join(TraceRun, TraceRun.run_id == TraceSession.run_id)
        .where(
            TraceRun.workflow_id == workflow_id,
            TraceSession.session_id == session_id,
        )
        .execution_options(populate_existing=True)
    )
    if row is None:
        return None
    parent_id: UUID | None = None
    if (
        row.parent_cli_session_id is not None
        and row.parent_cli_session_id != row.cli_session_id
    ):
        parent_id = await session.scalar(
            sa.select(TraceSession.session_id).where(
                TraceSession.run_id == row.run_id,
                TraceSession.cli == row.cli,
                TraceSession.cli_session_id == row.parent_cli_session_id,
            )
        )
    return _session_read(row, parent_id)
