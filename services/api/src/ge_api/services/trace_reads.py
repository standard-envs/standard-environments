"""Authorized reads of live workflow runs and sessions, using trace-folder access."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from functools import reduce
from typing import Annotated, NamedTuple
from uuid import UUID

import sqlalchemy as sa
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import in_arrays, text_array
from ge_api.db.tables import (
    GatewayKeyRun,
    TraceFolder,
    TraceRun,
    TraceSession,
    TraceSource,
)
from ge_api.services import live_metrics
from ge_api.services.traces import (
    TraceNotFound,
    opens_workflow,
    readable_trace_folders,
)
from ge_cli_core.workflow_outcomes import WorkflowOutcomes
from ge_core.gateway_key_runs import gateway_run_id
from ge_core.live_relay import workflow_run_prefix
from ge_core.ports.identity import Principal


def _finite_total(costs: list[float]) -> float | None:
    """The sum of the session figures, or ``None`` when none exist or it overflows."""
    if not costs:
        return None
    total = sum(costs)
    return total if math.isfinite(total) else None


class WorkflowGatewayCost(BaseModel):
    """Recorded spend on the opening key and the number of calls with a price."""

    cost_usd: float | None
    cost_usd_known: int
    call_count: int


class WorkflowRunGatewayCost(WorkflowGatewayCost):
    """Distinct gateway summaries and the separate estimate for uncovered sessions."""

    unmatched_session_count: int
    unmatched_estimated_cost_usd: float | None


class WorkflowMetricRead(BaseModel):
    """One live metric figure with its observed versus eligible coverage."""

    value: (
        Annotated[int, Field(ge=0)]
        | Annotated[float, Field(ge=0, allow_inf_nan=False)]
        | None
    )
    source: str
    covered: int = Field(ge=0)
    eligible: int = Field(ge=0)


class WorkflowMetricsRead(BaseModel):
    """Summed live session metrics and how many sessions contributed."""

    measured_sessions: int = Field(ge=0)
    total_sessions: int = Field(ge=0)
    measures: dict[str, WorkflowMetricRead]


class WorkflowSessionTotals(BaseModel):
    """Usage and the number of sessions contributing to the estimate."""

    total_sessions: int
    priced_sessions: int
    step_count: int
    total_tokens: int | None
    estimated_cost_usd: float | None = None


class WorkflowAgentRead(WorkflowSessionTotals):
    """A seat's sessions in start order, grouped by CLI when the seat is absent."""

    label: str
    seat: str | None
    session_ids: list[UUID]
    started_at: datetime
    last_activity_at: datetime
    metrics: WorkflowMetricsRead | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class WorkflowRunRead(WorkflowSessionTotals):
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
    outcomes: WorkflowOutcomes | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    session_count: int
    gateway_cost: WorkflowRunGatewayCost | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class WorkflowRunsRead(BaseModel):
    """One page of a workflow's live runs, newest start first."""

    runs: list[WorkflowRunRead]


class WorkflowLaneRead(BaseModel):
    """A lane's run count, whether any run is open, and its newest run."""

    name: str
    runs: int
    has_open_run: bool
    newest: WorkflowRunRead


class WorkflowLanesRead(BaseModel):
    """A workflow's lanes that have a run, ordered by their newest run's activity."""

    lanes: list[WorkflowLaneRead]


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
    gateway_cost: WorkflowGatewayCost | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    gateway_cost_included_in_parent: bool | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    trace_group_id: UUID | None
    started_at: datetime
    last_event_at: datetime
    ended_at: datetime | None


class WorkflowRunDetailRead(WorkflowRunRead):
    """One run with sessions in start order and agents in first appearance order."""

    sessions: list[WorkflowSessionRead]
    agents: list[WorkflowAgentRead]
    metrics: WorkflowMetricsRead | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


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
                TraceFolder.files_owner,
                TraceRun.lane,
                TraceRun.folder,
                TraceRun.ended_at,
            )
            .select_from(TraceRun)
            .join(TraceFolder, TraceFolder.folder_id == TraceRun.workflow_id)
            .where(TraceRun.workflow_id == workflow_id, TraceRun.run_id == run_id)
        )
    ).one_or_none()
    if row is None:
        raise TraceNotFound
    return ResolvedSavedRun(*row)


class _CostSession(NamedTuple):
    """Session columns needed to match gateway calls and separate estimates."""

    session_id: str
    cli: str
    cli_session_id: str
    parent_cli_session_id: str | None
    se_key_prefix: str | None
    last_batch: int
    estimated_cost_usd: float | None


class _Summary(NamedTuple):
    """Keep the stored decimal until the run's distinct summaries are summed."""

    cost: Decimal
    known: int
    calls: int

    def read(self) -> WorkflowGatewayCost:
        """Distinguish a known zero from a missing or unrepresentable price."""
        amount = float(self.cost)
        return WorkflowGatewayCost(
            cost_usd=amount if self.known and math.isfinite(amount) else None,
            cost_usd_known=self.known,
            call_count=self.calls,
        )


@dataclass
class _GatewayCosts:
    """Owner-only figures for the runs and sessions in this response."""

    runs: dict[UUID, WorkflowRunGatewayCost] = field(default_factory=dict)
    sessions: dict[str, _Summary] = field(default_factory=dict)
    helpers: set[str] = field(default_factory=set)

    def add_run(
        self,
        run_id: UUID,
        rows: list[_CostSession],
        keys: dict[str, tuple[str, str]],
        summaries: dict[tuple[str, str], _Summary],
    ) -> None:
        """Count a key's summary once and omit estimates covered by an ancestor."""
        matched = {}
        children: dict[tuple[str, str], list[_CostSession]] = defaultdict(list)
        pending = []
        for row in rows:
            # Review P2: Claude Code 2.1.354 and Codex 0.179.0 helpers sent the
            # lead's session header. Adding their estimates would count them twice.
            if row.parent_cli_session_id and row.cli in (
                TraceSource.CLAUDE_CODE,
                TraceSource.CODEX,
            ):
                children[row.cli, row.parent_cli_session_id].append(row)
            key = keys.get(row.session_id)
            if key is not None and key in summaries:
                matched[key] = summaries[key]
                self.sessions[row.session_id] = summaries[key]
                pending.append(row)
        # Review #4476: with no match, estimated_cost_usd already covers the run.
        # A gateway_cost with zero calls would suggest a bill where none was found.
        if not matched:
            return
        while pending:
            parent = pending.pop()
            for child in children.get((parent.cli, parent.cli_session_id), []):
                if (
                    child.session_id not in self.sessions
                    and child.session_id not in self.helpers
                ):
                    self.helpers.add(child.session_id)
                    pending.append(child)
        remaining = [
            row
            for row in rows
            if row.session_id not in self.sessions
            and row.session_id not in self.helpers
        ]
        unpriced = any(
            row.last_batch and row.estimated_cost_usd is None for row in remaining
        )
        # The list's jsonb projection can decode whole float8 amounts as integers.
        estimates = [
            float(row.estimated_cost_usd)
            for row in remaining
            if row.estimated_cost_usd is not None
        ]
        total = _Summary(
            sum((item.cost for item in matched.values()), Decimal(0)),
            sum(item.known for item in matched.values()),
            sum(item.calls for item in matched.values()),
        )
        self.runs[run_id] = WorkflowRunGatewayCost(
            **total.read().model_dump(),
            unmatched_session_count=len(remaining),
            unmatched_estimated_cost_usd=None if unpriced else _finite_total(estimates),
        )


async def _gateway_costs(
    session: AsyncSession, owner: str, groups: dict[UUID, list[_CostSession]]
) -> _GatewayCosts:
    """Fetch one page of summaries by owner and paired prefix and run ID."""
    costs = _GatewayCosts()
    keys = {
        row.session_id: (
            prefix,
            gateway_run_id(owner, prefix, "session", row.cli_session_id),
        )
        for rows in groups.values()
        for row in rows
        if (prefix := row.se_key_prefix) and row.cli_session_id
    }
    if not keys:
        return costs
    prefixes, ids = zip(*set(keys.values()), strict=True)
    table = GatewayKeyRun
    result = await session.execute(
        sa.select(
            table.se_key_prefix,
            table.run_id,
            table.cost_usd,
            table.cost_usd_known,
            table.call_count,
        ).where(
            table.user_id == owner,
            in_arrays(
                (table.se_key_prefix, table.run_id),
                text_array(prefixes),
                text_array(ids),
            ),
        )
    )
    summaries = {
        (prefix, key): _Summary(amount, known, calls)
        for prefix, key, amount, known, calls in result.all()
    }
    for run_id, rows in groups.items():
        costs.add_run(run_id, rows, keys, summaries)
    return costs


def _run_read(
    run: TraceRun,
    totals: WorkflowSessionTotals,
    *,
    gateway_cost: WorkflowRunGatewayCost | None = None,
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
        outcomes=WorkflowOutcomes.model_validate(run.outcomes)
        if run.outcomes is not None
        else None,
        session_count=totals.total_sessions,
        **totals.model_dump(),
        gateway_cost=gateway_cost,
    )


def _session_read(
    row: TraceSession,
    parent_session_id: UUID | None,
    costs: _GatewayCosts | None = None,
) -> WorkflowSessionRead:
    """Project one `TraceSession` row into wire shape without `se_key_prefix`."""
    summary = costs.sessions.get(str(row.session_id)) if costs else None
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
        gateway_cost=summary.read() if summary is not None else None,
        gateway_cost_included_in_parent=True
        if costs and str(row.session_id) in costs.helpers
        else None,
        trace_group_id=row.trace_group_id,
        started_at=row.started_at,
        last_event_at=row.last_event_at,
        ended_at=row.ended_at,
    )


async def _require_workflow_read(
    session: AsyncSession, principal: Principal, workflow_id: UUID
) -> bool:
    """Return whether the reader owns the workflow, raising for an unreadable ID."""
    owned = await opens_workflow(session, principal, workflow_id)
    if owned is None:
        raise TraceNotFound
    return owned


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
    owned = await _require_workflow_read(session, principal, workflow_id)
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
    return await _run_reads(session, principal, owned, runs)


def _last_activity(row: WorkflowRunRead | WorkflowSessionRead) -> datetime:
    """A batch can arrive after the run or session ends."""
    return max(row.last_event_at, row.ended_at or row.last_event_at)


async def list_workflow_lanes(
    session: AsyncSession, principal: Principal, workflow_id: UUID
) -> list[WorkflowLaneRead]:
    """List lanes by their newest run's activity, then by name."""
    owned = await _require_workflow_read(session, principal, workflow_id)
    rows = (
        await session.execute(
            sa.select(
                TraceRun,
                sa.func.count().over(partition_by=TraceRun.lane),
                sa.func.bool_or(TraceRun.ended_at.is_(None)).over(
                    partition_by=TraceRun.lane
                ),
            )
            .where(TraceRun.workflow_id == workflow_id)
            # The newest run of each lane, by the runs list's order.
            .distinct(TraceRun.lane)
            .order_by(TraceRun.lane, TraceRun.started_at.desc(), TraceRun.run_id.asc())
        )
    ).all()
    newest = await _run_reads(session, principal, owned, [run for run, _, _ in rows])
    lanes = [
        WorkflowLaneRead(
            name=run.lane, runs=count, has_open_run=has_open_run, newest=run
        )
        for run, (_, count, has_open_run) in zip(newest, rows, strict=True)
    ]
    # Review, shown invalid: "rank a lane by all its runs". By design its newest run
    # alone places it: an older run still going does not move it up.
    return sorted(
        lanes,
        key=lambda lane: (-_last_activity(lane.newest).timestamp(), lane.name),
    )


async def _run_reads(
    session: AsyncSession, principal: Principal, owned: bool, runs: list[TraceRun]
) -> list[WorkflowRunRead]:
    """*runs* in order, each with its sessions' sums and the owner's gateway cost."""
    if not runs:
        return []
    run_ids = [run.run_id for run in runs]
    # Review #4476 (2026-12-23): detail already loads every session in a run.
    # At 50k sessions, tracemalloc peaked at 1,720 bytes/session on the list
    # before deferring cost models, versus 3,301 on main detail. DB memory unmeasured.
    projection = []
    if owned:
        projection.append(
            sa.func.jsonb_agg(
                sa.func.jsonb_build_array(
                    *(getattr(TraceSession, name) for name in _CostSession._fields)
                )
            )
        )
    grouped = (
        await session.execute(
            sa.select(
                TraceSession.run_id,
                sa.func.count(TraceSession.session_id),
                sa.func.coalesce(sa.func.sum(TraceSession.step_count), 0),
                sa.func.sum(TraceSession.total_tokens),
                sa.func.sum(sa.cast(TraceSession.estimated_cost_usd, sa.Numeric)),
                sa.func.count(TraceSession.estimated_cost_usd),
                *projection,
            )
            .where(TraceSession.run_id.in_(run_ids))
            .group_by(TraceSession.run_id)
        )
    ).all()
    costs = _GatewayCosts()
    if owned:
        costs = await _gateway_costs(
            session,
            principal.user_id,
            {row[0]: [_CostSession(*values) for values in row[-1]] for row in grouped},
        )
    counts = {
        run_id: WorkflowSessionTotals(
            total_sessions=int(sessions),
            priced_sessions=int(priced),
            step_count=int(steps),
            total_tokens=int(tokens) if tokens is not None else None,
            estimated_cost_usd=_finite_total([float(cost)] if cost is not None else []),
        )
        for run_id, sessions, steps, tokens, cost, priced, *_ in grouped
    }
    empty = _session_totals([])
    return [
        _run_read(
            run,
            counts.get(run.run_id, empty),
            gateway_cost=costs.runs.get(run.run_id),
        )
        for run in runs
    ]


def _session_totals(sessions: list[WorkflowSessionRead]) -> WorkflowSessionTotals:
    """Sum reported values, counting a zero estimate as priced."""
    tokens = [s.total_tokens for s in sessions if s.total_tokens is not None]
    costs = [s.estimated_cost_usd for s in sessions if s.estimated_cost_usd is not None]
    return WorkflowSessionTotals(
        total_sessions=len(sessions),
        priced_sessions=len(costs),
        step_count=sum(s.step_count for s in sessions),
        total_tokens=sum(tokens) if tokens else None,
        estimated_cost_usd=_finite_total(costs),
    )


def _live_metrics(rows: Sequence[TraceSession]) -> WorkflowMetricsRead | None:
    """Sum stored metrics for sessions matching `last_batch`, or None if none do."""
    valid = [
        totals
        for row in rows
        if (totals := live_metrics.totals_through(row.metrics, row.last_batch))
        is not None
    ]
    if not valid:
        return None
    # Review note (STA-1942): add_totals intentionally drops counters absent from any
    # session so partial-schema counters never read as whole totals (ADR-0079).
    combined = reduce(live_metrics.add_totals, valid)
    return WorkflowMetricsRead(
        measured_sessions=len(valid),
        total_sessions=len(rows),
        measures={
            key: WorkflowMetricRead.model_validate(item)
            for key, item in live_metrics.measures(combined).items()
        },
    )


def _agent_reads(
    sessions: list[WorkflowSessionRead], rows: Sequence[TraceSession]
) -> list[WorkflowAgentRead]:
    """Keep session order and separate seats from CLIs with the same name."""
    groups: dict[
        tuple[str | None, str], list[tuple[WorkflowSessionRead, TraceSession]]
    ] = defaultdict(list)
    for session, row in zip(sessions, rows, strict=True):
        groups[session.seat, session.seat or session.cli].append((session, row))
    return [
        WorkflowAgentRead(
            label=label,
            seat=seat,
            session_ids=[s.session_id for s, _ in chain],
            started_at=chain[0][0].started_at,
            last_activity_at=max(_last_activity(s) for s, _ in chain),
            metrics=_live_metrics([row for _, row in chain]),
            **_session_totals([s for s, _ in chain]).model_dump(),
        )
        for (seat, label), chain in groups.items()
    ]


async def read_workflow_run(
    session: AsyncSession,
    principal: Principal,
    workflow_id: UUID,
    run_id: UUID,
) -> WorkflowRunDetailRead:
    """Read one authorized workflow run and its sessions, oldest start first."""
    owned = await _require_workflow_read(session, principal, workflow_id)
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
    gateway = _GatewayCosts()
    if owned:
        projected = [
            _CostSession(
                str(row.session_id),
                row.cli,
                row.cli_session_id,
                row.parent_cli_session_id,
                row.se_key_prefix,
                row.last_batch,
                row.estimated_cost_usd,
            )
            for row in rows
        ]
        gateway = await _gateway_costs(session, principal.user_id, {run_id: projected})
    sessions = [
        _session_read(
            row,
            by_cli.get((row.cli, row.parent_cli_session_id))
            if row.parent_cli_session_id is not None
            and row.parent_cli_session_id != row.cli_session_id
            else None,
            gateway,
        )
        for row in rows
    ]
    return WorkflowRunDetailRead(
        **_run_read(
            run,
            _session_totals(sessions),
            gateway_cost=gateway.runs.get(run_id),
        ).model_dump(),
        sessions=sessions,
        agents=_agent_reads(sessions, rows),
        metrics=_live_metrics(rows),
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
                TraceFolder.files_owner,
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
