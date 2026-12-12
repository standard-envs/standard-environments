"""Time to first token per trial: a gateway-routed job's calls to its own model, each
placed in the one trial whose agent window holds it (ADR-0035)."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import in_arrays, text_array, uuid_array
from ge_api.db.tables import GatewayCallRecord, JobGatewayRoute, Trial
from ge_api.db.tables.gateway_routes import TTFT_CALL_PREDICATE
from ge_core.harbor.step_agents import steps_with_agent

Window = tuple[datetime, datetime]


@dataclass(frozen=True)
class GatewayCall:
    """One job-key call to the job's own model, as its call record stores it."""

    started_at: datetime
    first_token_at: datetime | None
    session: str | None = None
    trial_id: str | None = None

    @property
    def delay_ms(self) -> float | None:
        """Return the delay when a first token arrived at or after the start."""
        if self.first_token_at is None or self.first_token_at < self.started_at:
            return None
        return (self.first_token_at - self.started_at).total_seconds() * 1000


def _instant(value: Any) -> datetime | None:
    """An ISO timestamp from Harbor's payload, read as UTC when it names no zone."""
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _window(timing: Any) -> Window | None:
    """One Harbor `TimingInfo` as an ordered span; anything else is no window."""
    if not isinstance(timing, Mapping):
        return None
    start, end = _instant(timing.get("started_at")), _instant(timing.get("finished_at"))
    return (start, end) if start and end and start <= end else None


def agent_windows(agent_execution: Any, step_results: Any) -> list[Window]:
    """The trial's agent phase, else each agent-running step's, as the agent time
    row reads them."""
    whole = _window(agent_execution)
    if whole or not isinstance(step_results, list):
        return [whole] if whole else []
    steps = steps_with_agent(step_results)
    spans = (_window(s.get("agent_execution")) for s in steps if isinstance(s, Mapping))
    return [span for span in spans if span]


class _CallPlacement:
    """Sweep one job's ordered calls, keeping samples and compact session evidence."""

    def __init__(self, windows: Mapping[UUID, Sequence[Window]]) -> None:
        """Index named trials and order window starts ahead of calls and ends."""
        self._named = {str(trial_id): trial_id for trial_id in windows}
        self._edges = iter(
            sorted(
                (moment, side, trial_id)
                for trial_id, spans in windows.items()
                for start, end in spans
                for moment, side in ((start, 0), (end, 2))
            )
        )
        self._edge = next(self._edges, None)
        self._active: Counter[UUID] = Counter()
        self._placed: dict[UUID, list[GatewayCall]] = defaultdict(list)
        self._owners: dict[str, UUID | None] = {}
        self._shared: list[tuple[GatewayCall, set[UUID]]] = []

    def add(self, call: GatewayCall) -> None:
        """Place a call using its named trial or the active windows."""
        while self._edge is not None and self._edge[:2] < (call.started_at, 1):
            _, side, trial_id = self._edge
            self._active[trial_id] += 1 if side == 0 else -1
            if not self._active[trial_id]:
                del self._active[trial_id]
            self._edge = next(self._edges, None)
        given = self._named.get((call.trial_id or "").lower())
        holders = {given} if given else self._active.keys()
        measured = call.delay_ms is not None
        if len(holders) == 1:
            (trial_id,) = holders
            if measured:
                self._placed[trial_id].append(call)
            if (
                call.session
                and self._owners.setdefault(call.session, trial_id) != trial_id
            ):
                self._owners[call.session] = None
        elif len(holders) > 1 and measured and call.session:
            self._shared.append((call, set(holders)))

    def finish(self) -> dict[UUID, list[GatewayCall]]:
        """Place overlapping samples whose session confirms a single covering trial."""
        for call, holders in self._shared:
            owner = self._owners.get(call.session or "")
            if owner is not None and owner in holders:
                self._placed[owner].append(call)
        return dict(self._placed)


def place_calls(
    windows: Mapping[UUID, Sequence[Window]], calls: Iterable[GatewayCall]
) -> dict[UUID, list[GatewayCall]]:
    """Place a batch of measured calls using the same sweep as the streamed reader."""
    placement = _CallPlacement(windows)
    for call in sorted(calls, key=lambda c: c.started_at):
        placement.add(call)
    return placement.finish()


def _ttft(calls: Sequence[GatewayCall]) -> tuple[float, ...]:
    """First-token delays of the calls that streamed one after they started."""
    return tuple(delay for call in calls if (delay := call.delay_ms) is not None)


async def trial_ttft(
    session: AsyncSession, jobs: Collection[UUID]
) -> dict[UUID, tuple[float, ...]]:
    """Each trial's first-token delays over its placed successful calls to its job's
    model; a job with no gateway route reads no call record."""
    # A call names the gateway entry its key maps the model to (`deployment_alias`).
    routes = {
        (str(row.job_id), model)
        for row in await session.execute(
            sa.select(
                JobGatewayRoute.job_id,
                JobGatewayRoute.model,
                JobGatewayRoute.deployment_alias,
            ).where(JobGatewayRoute.job_id == sa.any_(uuid_array(jobs)))
        )
        for model in (row.model, row.deployment_alias)
        if model
    }
    if not routes:
        return {}
    job_ids, models = zip(*routes, strict=True)
    route_scope = in_arrays(
        (GatewayCallRecord.job_id, GatewayCallRecord.model),
        text_array(job_ids),
        text_array(models),
    )
    measured = GatewayCallRecord.first_token_at >= GatewayCallRecord.started_at
    routed = (
        sa.select(
            GatewayCallRecord.job_id,
            GatewayCallRecord.started_at,
            GatewayCallRecord.first_token_at,
            GatewayCallRecord.session,
            GatewayCallRecord.trial_id,
            sa.func.bool_or(measured)
            .over(partition_by=(GatewayCallRecord.job_id, GatewayCallRecord.session))
            .label("has_sample"),
        )
        .where(route_scope, sa.text(TTFT_CALL_PREDICATE))
        .subquery()
    )
    windows: dict[str, dict[UUID, list[Window]]] = defaultdict(dict)
    for row in await session.execute(
        sa.select(
            Trial.trial_id,
            Trial.job_id,
            Trial.harbor_payload["agent_execution"].label("agent_execution"),
            Trial.harbor_payload["step_results"].label("step_results"),
        ).where(Trial.job_id == sa.any_(uuid_array(UUID(job) for job in set(job_ids))))
    ):
        windows[str(row.job_id)][row.trial_id] = agent_windows(
            row.agent_execution, row.step_results
        )
    placements = {job: _CallPlacement(spans) for job, spans in windows.items()}
    rows = await session.stream(
        sa.select(
            routed.c.job_id,
            routed.c.started_at,
            routed.c.first_token_at,
            routed.c.session,
            routed.c.trial_id,
        )
        .where(routed.c.has_sample)
        .order_by(routed.c.job_id, routed.c.started_at)
    )
    async for row in rows:
        if placement := placements.get(row.job_id):
            placement.add(
                GatewayCall(
                    row.started_at, row.first_token_at, row.session, row.trial_id
                )
            )
    return {
        trial_id: _ttft(calls)
        for placement in placements.values()
        for trial_id, calls in placement.finish().items()
    }
